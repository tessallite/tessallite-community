"""
PostgreSQL wire protocol v3 framing helpers.

Implements the subset of the PostgreSQL frontend/backend protocol required
for JDBC BI tool connectivity:

  Client → Server (frontend messages):
    SSLRequest (80877103)
    StartupMessage (protocol 196608)
    Query ('Q')
    Terminate ('X')

  Server → Client (backend messages):
    AuthenticationOK ('R')
    ParameterStatus ('S')
    BackendKeyData ('K')
    ReadyForQuery ('Z')
    RowDescription ('T')
    DataRow ('D')
    CommandComplete ('C')
    ErrorResponse ('E')
    EmptyQueryResponse ('I')
    NoticeResponse ('N')

Wire encoding: big-endian, length prefix includes itself (4 bytes).
Startup/SSLRequest are headerless (no type byte).
All other messages: 1-byte type tag + 4-byte length (including length field).
"""
from __future__ import annotations

import datetime as _dt
import decimal as _decimal
import re
import struct
import uuid as _uuid
from typing import Any

from src.jdbc.pg_catalogue_layout import setting_value


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SSL_REQUEST_CODE = 80877103   # 1234 5679 in big-endian 32-bit int
CANCEL_REQUEST_CODE = 80877102  # 1234 5678 — CancelRequest (F-001-12)
PROTOCOL_VERSION = 196608     # 3.0  (major 3 << 16 | minor 0)

# F-001-07: pre-auth frame-length caps so a client cannot force ~4 GiB
# allocations per frame on the public listener. PostgreSQL itself rejects
# oversize startup packets; regular messages are bounded a few MB.
MAX_STARTUP_LEN = 10 * 1024          # 10 KB — startup / SSL / cancel
MAX_MESSAGE_LEN = 16 * 1024 * 1024   # 16 MB — regular protocol messages


class FrameTooLargeError(ValueError):
    """Raised when a client-declared frame length exceeds the allowed bound."""


class ParamDecodeError(ValueError):
    """A bound parameter cannot be terminated into a safe typed SQL literal.

    Wave C #6: the gateway TERMINATES pgwire Bind parameters into typed safe SQL
    literals; it must never GUESS a value. This is raised for an unsupported
    parameter type OID, or a binary encoding it cannot decode exactly (unknown
    OID, wrong byte width, or invalid UTF-8). The Bind handler maps it to a stable
    protocol ErrorResponse (``sqlstate``) instead of inlining a guessed value that
    could silently change a number. Carries a stable SQLSTATE (default
    ``0A000`` feature_not_supported; ``22P03`` invalid_binary_representation for a
    malformed binary payload).
    """

    def __init__(self, message: str, sqlstate: str = "0A000"):
        super().__init__(message)
        self.sqlstate = sqlstate


def _checked_frame_length(length: int, limit: int) -> int:
    """Validate the declared frame length against *limit* (F-001-07)."""
    if length < 4 or (length - 4) > limit:
        raise FrameTooLargeError(
            f"Declared frame length {length} exceeds limit {limit + 4}"
        )
    return length

# Authentication response codes
AUTH_OK = 0
AUTH_CLEARTEXT = 3

# Transaction status bytes (ReadyForQuery)
TXN_IDLE = b"I"
TXN_IN_TXN = b"T"
TXN_FAILED = b"E"

# PostgreSQL type OIDs used for column descriptions
OID_TEXT = 25
OID_INT2 = 21
OID_INT4 = 23
OID_INT8 = 20
OID_FLOAT4 = 700
OID_FLOAT8 = 701
OID_BOOL = 16
OID_BYTEA = 17
OID_NUMERIC = 1700
OID_DATE = 1082
OID_TIME = 1083
OID_TIMESTAMP = 1114
OID_TIMESTAMPTZ = 1184
OID_TIMETZ = 1266

# These types use UTF-8 bytes for both binary parameters and binary results.
_TEXTLIKE_OIDS = frozenset({
    OID_TEXT, 1043, 1042, 19,  # text/varchar/char(n)/name
})

# OIDs the gateway can encode in the PostgreSQL BINARY wire format. This is an
# ALLOW-list, not a deny-list. A type OID absent from it has no binary encoder,
# so a requested binary result format is refused explicitly with an
# ErrorResponse rather than silently downgraded to text.
#
# Bug-3655 originally listed the INVERSE — the six types with no encoder — and
# forced their format code to 0 so ``row_description`` and ``data_row`` stayed in
# lockstep. That reasoning holds only for a client that reads the RowDescription
# the gateway sends alongside the rows. A prepared-statement client does not: it
# fixes the result formats from the STATEMENT description at Bind time and never
# re-reads them, so it requested binary NUMERIC, received text, and decoded
# garbage (asyncpg: ``insufficient data in buffer``). A server may not downgrade
# a format the client asked for, so the encoders below implement the six types
# and unsupported binary formats are refused instead of substituted.
_BINARY_ENCODABLE_OIDS = frozenset({
    *_TEXTLIKE_OIDS, OID_BOOL, OID_BYTEA, OID_INT2, OID_INT4, OID_INT8, 26,  # 26 = oid
    OID_FLOAT4, OID_FLOAT8,
    OID_NUMERIC, OID_DATE, OID_TIME, OID_TIMETZ, OID_TIMESTAMP, OID_TIMESTAMPTZ,
    18,  # PostgreSQL internal one-byte "char"
})


class BinaryEncodeError(Exception):
    """A value cannot be encoded in the result format its column advertises.

    Raised instead of silently falling back to text bytes: under a binary format
    code the client parses the payload as binary, so a text fallback is not a
    degradation, it is a corrupted value. Query handlers convert encoding
    failures into an ErrorResponse.
    """

    def __init__(self, message: str, sqlstate: str = "22P03"):
        super().__init__(message)
        self.sqlstate = sqlstate


def _check_binary_result_oid(fmt: int, oid: int) -> None:
    """Refuse a binary request for an OID with no binary encoder."""
    if fmt == 1 and oid not in _BINARY_ENCODABLE_OIDS:
        raise BinaryEncodeError(
            f"binary result format is not supported for type OID {oid}; "
            "request text format for this column",
            sqlstate="0A000",
        )


def _validated_result_format(requested_fmt: int, oid: int) -> int:
    """Return *requested_fmt* after checking the gateway can honour it.

    Format codes other than text (0) and binary (1) are invalid. A binary
    request for an OID absent from ``_BINARY_ENCODABLE_OIDS`` is refused
    explicitly: the client decodes the payload using the format it asked for,
    so substituting text would corrupt the value.
    """
    if requested_fmt not in (0, 1):
        raise BinaryEncodeError(
            f"unsupported format code: {requested_fmt}", sqlstate="22023",
        )
    _check_binary_result_oid(requested_fmt, oid)
    return requested_fmt


def validate_result_formats(
    col_oids: list[int],
    result_formats: list[int] | None,
    *,
    validate_codes: bool = True,
) -> None:
    """Validate requested result formats against the binary encoder registry.

    Applies to every column the result carries. With ``validate_codes=False``
    only binary-type support is checked, which lets a caller reject an
    unsupported binary column before its rows are admitted while leaving
    invalid format-code reporting to the tuple-output path.
    """
    if not result_formats:
        return
    for idx, oid in enumerate(col_oids):
        fmt = _result_format_for_col(result_formats, idx)
        if validate_codes:
            _validated_result_format(fmt, oid)
        else:
            _check_binary_result_oid(fmt, oid)


# ---------------------------------------------------------------------------
# Low-level read helpers
# ---------------------------------------------------------------------------

async def read_bytes(reader, n: int) -> bytes:
    """Read exactly *n* bytes from an asyncio StreamReader."""
    data = await reader.readexactly(n)
    return data


async def read_startup(reader) -> dict[str, Any]:
    """
    Read an SSLRequest, CancelRequest or StartupMessage (no type byte).

    Returns a dict with key "type":
      {"type": "ssl"}
      {"type": "cancel", "pid": int, "secret": int}
      {"type": "startup", "params": {key: value, ...}}
    """
    length_bytes = await read_bytes(reader, 4)
    length = struct.unpack("!I", length_bytes)[0]
    _checked_frame_length(length, MAX_STARTUP_LEN)
    payload = await read_bytes(reader, length - 4)

    if len(payload) < 4:
        raise ValueError("Startup frame is missing its protocol code")
    code = struct.unpack("!I", payload[:4])[0]

    if code == SSL_REQUEST_CODE:
        if len(payload) != 4:
            raise ValueError("Invalid SSLRequest length")
        return {"type": "ssl"}

    if code == CANCEL_REQUEST_CODE:
        if len(payload) != 12:
            raise ValueError("Invalid CancelRequest length")
        pid, secret = struct.unpack("!II", payload[4:])
        return {"type": "cancel", "pid": pid, "secret": secret}

    if code == PROTOCOL_VERSION:
        # Parse NUL-terminated key/value pairs
        params: dict[str, str] = {}
        rest = payload[4:]
        parts = rest.split(b"\x00")
        # parts = [key, val, key, val, ..., ""]
        it = iter(parts)
        for key_b in it:
            if not key_b:
                break
            val_b = next(it, b"")
            params[key_b.decode()] = val_b.decode()
        return {"type": "startup", "params": params}

    raise ValueError(f"Unexpected startup code: {code}")


async def read_password_message(reader) -> str:
    """
    Read a PasswordMessage ('p') sent by the client after an auth challenge.

    Returns the password string (strips trailing NUL).
    Raises ValueError if the message type is not 'p'.
    """
    type_byte = await read_bytes(reader, 1)
    length_bytes = await read_bytes(reader, 4)
    length = struct.unpack("!I", length_bytes)[0]
    _checked_frame_length(length, MAX_STARTUP_LEN)
    payload = await read_bytes(reader, length - 4)
    if type_byte != b"p":
        raise ValueError(f"Expected PasswordMessage ('p'), got {type_byte!r}")
    return payload.rstrip(b"\x00").decode("utf-8", errors="replace")


async def read_message(reader) -> tuple[str, bytes]:
    """
    Read a standard frontend message: 1-byte type + 4-byte length + payload.

    Returns (type_char, payload_bytes).
    """
    type_byte = await read_bytes(reader, 1)
    length_bytes = await read_bytes(reader, 4)
    length = struct.unpack("!I", length_bytes)[0]
    _checked_frame_length(length, MAX_MESSAGE_LEN)
    payload = await read_bytes(reader, length - 4)
    return type_byte.decode("ascii"), payload


# ---------------------------------------------------------------------------
# Backend message builders
# ---------------------------------------------------------------------------

def _msg(type_byte: str, payload: bytes) -> bytes:
    """Build a standard backend message."""
    length = len(payload) + 4  # includes the 4-byte length field
    return type_byte.encode("ascii") + struct.pack("!I", length) + payload


def ssl_deny() -> bytes:
    return b"N"


def ssl_accept() -> bytes:
    return b"S"


def authentication_ok() -> bytes:
    """AuthenticationOK (R)."""
    return _msg("R", struct.pack("!I", AUTH_OK))


def authentication_cleartext_password() -> bytes:
    """AuthenticationCleartextPassword (R, code 3) — request password from client."""
    return _msg("R", struct.pack("!I", AUTH_CLEARTEXT))


def parameter_status(name: str, value: str) -> bytes:
    """ParameterStatus (S)."""
    payload = name.encode() + b"\x00" + value.encode() + b"\x00"
    return _msg("S", payload)


def backend_key_data(pid: int = 1, secret: int = 0) -> bytes:
    """BackendKeyData (K)."""
    return _msg("K", struct.pack("!II", pid, secret))


def ready_for_query(status: bytes = TXN_IDLE) -> bytes:
    """ReadyForQuery (Z)."""
    return _msg("Z", status)


def row_description(
    columns: list[tuple[str, int]],
    result_formats: list[int] | None = None,
) -> bytes:
    """RowDescription (T).

    columns: list of (name, type_oid).
    When *result_formats* specifies binary (1), the per-column format code
    is set accordingly so the client knows how to decode DataRow values.
    """
    n = len(columns)
    payload = struct.pack("!H", n)
    for i, (name, oid) in enumerate(columns):
        fmt = _result_format_for_col(result_formats, i)
        payload += (
            name.encode() + b"\x00"      # column name, NUL-terminated
            + struct.pack("!I", 0)        # table OID (0 = not a table column)
            + struct.pack("!H", 0)        # column attribute number
            + struct.pack("!I", oid)      # type OID
            + struct.pack("!H", -1 & 0xFFFF)  # type size (-1 = variable)
            + struct.pack("!I", -1 & 0xFFFFFFFF)  # type modifier
            + struct.pack("!H", fmt)      # format code
        )
    return _msg("T", payload)


def data_row(
    values: list[str | None],
    result_formats: list[int] | None = None,
    col_oids: list[int] | None = None,
) -> bytes:
    """DataRow (D).

    When *result_formats* requests binary (1), values are encoded using
    the PG binary wire format for the column's type OID.  Otherwise
    values are text-encoded (format code 0).  None → NULL (-1 length).
    """
    n = len(values)
    payload = struct.pack("!H", n)
    for i, v in enumerate(values):
        oid = col_oids[i] if col_oids and i < len(col_oids) else OID_TEXT
        fmt = _validated_result_format(
            _result_format_for_col(result_formats, i), oid,
        )
        # PostgreSQL prepares formats before reading even an all-NULL tuple.
        # Describe reports the requested code; validation belongs to output.
        if v is None:
            payload += struct.pack("!i", -1)
            continue
        try:
            if fmt == 1:
                encoded = _encode_binary_value(str(v), oid)
            else:
                text = str(v)
                if oid == OID_BOOL:
                    text = "t" if _parse_boolean(text) else "f"
                elif oid == OID_BYTEA:
                    text = "\\x" + _parse_bytea(text).hex()
                elif oid in (OID_TIMESTAMP, OID_TIMESTAMPTZ):
                    try:
                        value = _parse_iso_datetime(text)
                    except BinaryEncodeError:
                        pass  # Other source timestamp spellings remain text values.
                    else:
                        if oid == OID_TIMESTAMPTZ and value.tzinfo is None:
                            value = value.replace(tzinfo=_dt.timezone.utc)
                        elif oid == OID_TIMESTAMP and value.tzinfo is not None:
                            value = value.astimezone(_dt.timezone.utc).replace(tzinfo=None)
                        text = str(value)
                elif oid == OID_TIMETZ:
                    try:
                        value = _parse_iso_time(text)
                    except BinaryEncodeError:
                        pass
                    else:
                        if value.tzinfo is not None:
                            # JSON's UTC "Z" is not PostgreSQL timetz text.
                            # psycopg2 interprets it as fractional digits.
                            text = str(value)
                encoded = text.encode("latin-1" if oid == 18 else "utf-8")
            payload += struct.pack("!I", len(encoded)) + encoded
        except (UnicodeError, struct.error) as exc:
            raise BinaryEncodeError("JDBC result value cannot be encoded") from exc
    return _msg("D", payload)


def _result_format_for_col(result_formats: list[int] | None, idx: int) -> int:
    if not result_formats:
        return 0
    if len(result_formats) == 1:
        return result_formats[0]
    if idx < len(result_formats):
        return result_formats[idx]
    return 0


# PostgreSQL's binary date/time epoch: 2000-01-01T00:00:00.
_PG_EPOCH_DATE = _dt.date(2000, 1, 1)
_PG_EPOCH_NAIVE = _dt.datetime(2000, 1, 1)
_PG_EPOCH_AWARE = _dt.datetime(2000, 1, 1, tzinfo=_dt.timezone.utc)

# NUMERIC sign words (see PostgreSQL ``src/backend/utils/adt/numeric.c``).
_NUMERIC_POS = 0x0000
_NUMERIC_NEG = 0x4000
_NUMERIC_NAN = 0xC000


def _encode_numeric_binary(text: str) -> bytes:
    """PG binary NUMERIC: ndigits, weight, sign, dscale + base-10000 digits.

    ``Decimal`` arithmetic is context-bound: ``abs()``, unary ``-`` and other
    operators round at the ambient decimal precision. Parse and split the
    exact coefficient as text so wide NUMERIC values cannot be silently
    changed before their wire representation is built.
    """
    raw = text.strip()
    try:
        value = _decimal.Decimal(raw)
    except (_decimal.InvalidOperation, ValueError) as exc:
        raise BinaryEncodeError(
            f"value {text!r} is not a valid NUMERIC for binary encoding"
        ) from exc
    if value.is_nan():
        return struct.pack("!hhHh", 0, 0, _NUMERIC_NAN, 0)
    if value.is_infinite():
        # PostgreSQL 14+ has ±Infinity numerics, but the gateway never produces
        # one; refuse rather than emit a representation the client may not know.
        raise BinaryEncodeError(
            f"value {text!r} is an infinite NUMERIC, which the gateway does "
            "not serve in binary format"
        )
    with _decimal.localcontext() as ctx:
        ctx.prec = _decimal.MAX_PREC
        sign = _NUMERIC_NEG if value < 0 else _NUMERIC_POS
        _sign, digits, exponent = value.copy_abs().as_tuple()
    exponent = int(exponent)
    digit_text = "".join(str(d) for d in digits) or "0"
    if exponent > 0:
        digit_text += "0" * exponent
        exponent = 0
    # dscale is the number of digits kept AFTER the decimal point, never negative.
    dscale = -exponent
    if len(digit_text) <= dscale:
        int_text = ""
        frac_text = digit_text.rjust(dscale, "0")
    else:
        split = len(digit_text) - dscale
        int_text = digit_text[:split]
        frac_text = digit_text[split:]

    # Integer side: base-10000 groups, most significant first.
    int_text = int_text.lstrip("0")
    lead = len(int_text) % 4
    int_groups: list[int] = []
    if lead:
        int_groups.append(int(int_text[:lead]))
    int_groups.extend(
        int(int_text[i:i + 4]) for i in range(lead, len(int_text), 4)
    )

    # Fraction side: pad the scale to a multiple of 4 so it splits into whole
    # base-10000 groups, most significant first.
    frac_groups: list[int] = []
    if dscale:
        padded_scale = ((dscale + 3) // 4) * 4
        frac_text = frac_text.ljust(padded_scale, "0")
        frac_groups = [
            int(frac_text[i:i + 4]) for i in range(0, padded_scale, 4)
        ]

    weight = len(int_groups) - 1
    all_groups = int_groups + frac_groups
    # Trim leading zero groups (adjusting weight) and trailing zero groups; PG
    # stores no leading/trailing all-zero digit words.
    while all_groups and all_groups[0] == 0:
        all_groups.pop(0)
        weight -= 1
    while all_groups and all_groups[-1] == 0:
        all_groups.pop()
    if not all_groups:
        # Exact zero: no digit words, weight 0, dscale preserved.
        return _pack_numeric_header(text, 0, 0, sign, dscale)
    payload = _pack_numeric_header(text, len(all_groups), weight, sign, dscale)
    for group in all_groups:
        payload += struct.pack("!h", group)
    return payload


def _pack_numeric_header(
    text: str, ndigits: int, weight: int, sign: int, dscale: int
) -> bytes:
    """Pack NUMERIC int16 header fields as a typed binary-encoding failure."""
    try:
        return struct.pack("!hhHh", ndigits, weight, sign, dscale)
    except struct.error as exc:
        raise BinaryEncodeError(
            f"value {text!r} does not fit the PostgreSQL NUMERIC wire format "
            f"(ndigits={ndigits}, weight={weight}, dscale={dscale})"
        ) from exc


def _parse_iso_datetime(text: str) -> _dt.datetime:
    raw = text.strip().replace(" ", "T", 1) if " " in text.strip() else text.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        return _dt.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise BinaryEncodeError(
            f"value {text!r} is not an ISO-8601 timestamp for encoding"
        ) from exc


def _encode_date_binary(text: str) -> bytes:
    """PG binary DATE: int32 days since 2000-01-01."""
    raw = text.strip()
    try:
        value = _dt.date.fromisoformat(raw)
    except ValueError:
        value = _parse_iso_datetime(raw).date()
    return struct.pack("!i", (value - _PG_EPOCH_DATE).days)


def _encode_timestamp_binary(text: str, *, aware: bool) -> bytes:
    """PG binary TIMESTAMP/TIMESTAMPTZ: int64 microseconds since 2000-01-01."""
    value = _parse_iso_datetime(text)
    if aware:
        if value.tzinfo is None:
            value = value.replace(tzinfo=_dt.timezone.utc)
        delta = value - _PG_EPOCH_AWARE
    else:
        if value.tzinfo is not None:
            value = value.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        delta = value - _PG_EPOCH_NAIVE
    micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return struct.pack("!q", micros)


def _parse_iso_time(text: str) -> _dt.time:
    raw = text.strip()
    try:
        return _dt.time.fromisoformat(raw)
    except ValueError as exc:
        raise BinaryEncodeError(
            f"value {text!r} is not an ISO-8601 time for binary encoding"
        ) from exc


def _encode_time_binary(text: str) -> bytes:
    """PG binary TIME: int64 microseconds since midnight."""
    value = _parse_iso_time(text)
    micros = (
        (value.hour * 3600 + value.minute * 60 + value.second) * 1_000_000
        + value.microsecond
    )
    return struct.pack("!q", micros)


def _encode_timetz_binary(text: str) -> bytes:
    """PG binary TIMETZ: int64 microseconds since midnight + int32 zone offset.

    The zone field is seconds WEST of UTC — the negation of Python's
    ``utcoffset()``, which counts seconds east.
    """
    value = _parse_iso_time(text)
    micros = (
        (value.hour * 3600 + value.minute * 60 + value.second) * 1_000_000
        + value.microsecond
    )
    offset = value.utcoffset()
    zone = -int(offset.total_seconds()) if offset is not None else 0
    return struct.pack("!qi", micros, zone)


def _parse_boolean(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in ("true", "t", "1", "yes", "y", "on"):
        return True
    if lowered in ("false", "f", "0", "no", "n", "off"):
        return False
    raise BinaryEncodeError(f"value {text!r} is not a valid BOOLEAN")


def _parse_bytea(text: str) -> bytes:
    """Decode the query-router's hex representation of bytes."""
    try:
        return bytes.fromhex(text.removeprefix("\\x"))
    except ValueError:
        raise BinaryEncodeError("A JDBC bytea value requires hex-encoded bytes.") from None


def _encode_binary_value(text: str, oid: int) -> bytes:
    """Encode a text string as PG binary wire format for the given OID.

    Raises :class:`BinaryEncodeError` when the value does not fit the type the
    column advertises. Falling back to text bytes (the pre-fix behaviour) is not
    safe here: the client parses the payload according to the BINARY format code
    it requested, so a text fallback silently corrupts the value rather than
    degrading it.
    """
    if oid == OID_BOOL:
        return b"\x01" if _parse_boolean(text) else b"\x00"
    if oid == OID_BYTEA:
        return _parse_bytea(text)
    if oid in (OID_INT2, OID_INT4, OID_INT8, 26):
        fmt = {OID_INT2: "!h", OID_INT4: "!i", 26: "!I", OID_INT8: "!q"}[oid]
        try:
            return struct.pack(fmt, int(text.strip()))
        except (ValueError, struct.error) as exc:
            raise BinaryEncodeError(
                f"value {text!r} does not fit the integer type (OID {oid}) "
                "its column advertises"
            ) from exc
    if oid in (OID_FLOAT4, OID_FLOAT8):
        fmt = "!f" if oid == OID_FLOAT4 else "!d"
        try:
            return struct.pack(fmt, float(text.strip()))
        except (ValueError, struct.error) as exc:
            raise BinaryEncodeError(
                f"value {text!r} is not a valid floating-point number for "
                f"binary encoding (OID {oid})"
            ) from exc
    if oid == OID_NUMERIC:
        return _encode_numeric_binary(text)
    if oid == OID_DATE:
        return _encode_date_binary(text)
    if oid == OID_TIME:
        return _encode_time_binary(text)
    if oid == OID_TIMETZ:
        return _encode_timetz_binary(text)
    if oid in (OID_TIMESTAMP, OID_TIMESTAMPTZ):
        return _encode_timestamp_binary(text, aware=(oid == OID_TIMESTAMPTZ))
    if oid == 18:
        try:
            raw = text.encode("latin-1")
        except UnicodeEncodeError as exc:
            raise BinaryEncodeError('value does not fit the one-byte "char" type') from exc
        if len(raw) != 1 or raw == b"\x00":
            raise BinaryEncodeError('value does not fit the one-byte "char" type')
        return raw
    # Text-like types in ``_BINARY_ENCODABLE_OIDS`` have no distinct binary
    # representation: the binary form IS the UTF-8 bytes. An OID absent from
    # that registry is refused before encoding by the result-format validation.
    return text.encode("utf-8")


def command_complete(tag: str) -> bytes:
    """CommandComplete (C). tag e.g. 'SELECT 5'."""
    return _msg("C", tag.encode() + b"\x00")


def empty_query_response() -> bytes:
    """EmptyQueryResponse (I)."""
    return _msg("I", b"")


def error_response(
    message: str,
    severity: str = "ERROR",
    code: str = "42601",
) -> bytes:
    """
    ErrorResponse (E).

    Sends minimal required fields: severity (S), code (C), message (M).
    """
    return _diagnostic_response("E", message, severity, code)


def notice_response(message: str, *, severity: str = "NOTICE", code: str = "00000") -> bytes:
    """NoticeResponse (N), using the same field framing as ErrorResponse."""
    return _diagnostic_response("N", message, severity, code)


def _diagnostic_response(kind: str, message: str, severity: str, code: str) -> bytes:
    payload = (
        b"S" + severity.encode() + b"\x00"
        + b"C" + code.encode() + b"\x00"
        + b"M" + message.replace("\x00", "").encode() + b"\x00"
        + b"\x00"
    )
    return _msg(kind, payload)


def parse_complete() -> bytes:
    """ParseComplete (1)."""
    return _msg("1", b"")


def bind_complete() -> bytes:
    """BindComplete (2)."""
    return _msg("2", b"")


def close_complete() -> bytes:
    """CloseComplete (3)."""
    return _msg("3", b"")


def no_data() -> bytes:
    """NoData (n) — sent in response to Describe when there are no columns."""
    return _msg("n", b"")


def portal_suspended() -> bytes:
    """PortalSuspended (s) — sent when Execute stops before exhausting all rows.

    Bug-6935: clients that request bounded fetches (max_rows > 0 in Execute)
    expect PortalSuspended followed by further Execute calls.
    """
    return _msg("s", b"")


def parameter_description(type_oids: list[int] | None = None) -> bytes:
    """ParameterDescription (t) — describes statement parameters.

    asyncpg expects this after Describe Statement (before RowDescription).
    The caller passes one OID per ``$N`` placeholder in the statement (the
    gateway retains declared types, using TEXT for unspecified positions);
    ``[]`` yields a count of 0.
    """
    oids = type_oids or []
    payload = struct.pack("!H", len(oids))
    for oid in oids:
        payload += struct.pack("!I", oid)
    return _msg("t", payload)


# ---------------------------------------------------------------------------
# Bind message parser
# ---------------------------------------------------------------------------


def peek_bind_names(payload: bytes) -> tuple[str, str]:
    """Extract only portal and statement names from a Bind payload (Bug-5187).

    This is a lightweight peek used to resolve the statement's declared
    parameter OIDs *before* the full Bind parse, so binary parameter
    decoding can use OID-driven logic instead of byte-length heuristics.
    """
    nul1 = payload.index(b"\x00", 0)
    portal = payload[:nul1].decode("utf-8", errors="replace")
    nul2 = payload.index(b"\x00", nul1 + 1)
    stmt = payload[nul1 + 1:nul2].decode("utf-8", errors="replace")
    return portal, stmt


_BYTEA_ESCAPE = re.compile(rb"\\(\\|[0-3][0-7]{2})?")


def _decode_text_bytea(data: bytes) -> bytes:
    """Decode PostgreSQL's hex or escape input format into raw bytes."""
    if data.startswith(b"\\x"):
        try:
            return bytes.fromhex(data[2:].decode("ascii"))
        except ValueError:
            raise ParamDecodeError("invalid hex bytea parameter", sqlstate="22P02") from None
    if b"\x00" in data:
        raise ParamDecodeError("text bytea parameter contains a NUL byte", sqlstate="22P02")

    def unescape(match: re.Match[bytes]) -> bytes:
        value = match[1]
        if value is None:
            raise ParamDecodeError("invalid escape in bytea parameter", sqlstate="22P02")
        return value if value == b"\\" else bytes((int(value, 8),))

    return _BYTEA_ESCAPE.sub(unescape, data)


def parse_bind_parameters(
    payload: bytes,
    param_oids: list[int] | None = None,
    undeclared_oid: int = 0,
    expected_param_count: int | None = None,
) -> tuple[str, str, list[str | bytes | None], list[int]]:
    """Parse a Bind message payload.

    Returns ``(portal, statement, params, result_format_codes)``.

    Parameter values are returned as text, raw bytes for bytea, or None for NULL.
    Binary-format values are decoded using the declared parameter OIDs
    from the Parse message (Bug-5187). When *param_oids* is provided,
    each binary parameter is decoded according to its declared type
    instead of guessing from byte length.
    ``result_format_codes`` contains the format codes the client requested
    for result columns (0 = text, 1 = binary).

    Bug-9235: *undeclared_oid* is the type used to decode a BINARY parameter
    whose Parse OID was 0 (or absent). PostgreSQL decodes such a value with the
    type it reported in ParameterDescription, so the caller passes the OID it
    advertised there. The default ``0`` keeps the strict refusal.
    The statement owner supplies *expected_param_count*; this is independent
    of how many parameter OIDs the client declared in Parse.
    """
    offset = 0
    declared_oids = param_oids or []

    nul = payload.index(b"\x00", offset)
    portal_name = payload[offset:nul].decode("utf-8", errors="replace")
    offset = nul + 1

    nul = payload.index(b"\x00", offset)
    stmt_name = payload[offset:nul].decode("utf-8", errors="replace")
    offset = nul + 1

    (num_fmt,) = struct.unpack_from("!H", payload, offset)
    offset += 2
    fmt_codes: list[int] = []
    for _ in range(num_fmt):
        (fc,) = struct.unpack_from("!H", payload, offset)
        fmt_codes.append(fc)
        offset += 2

    (num_params,) = struct.unpack_from("!H", payload, offset)
    offset += 2
    if num_fmt > 1 and num_fmt != num_params:
        raise ParamDecodeError(
            f"bind message has {num_fmt} parameter formats but {num_params} parameters",
            sqlstate="08P01",
        )
    if expected_param_count is not None and num_params != expected_param_count:
        raise ParamDecodeError(
            f"bind message supplies {num_params} parameters, but statement requires {expected_param_count}",
            sqlstate="08P01",
        )
    if any(code not in (0, 1) for code in fmt_codes):
        raise ParamDecodeError("unsupported parameter format code", sqlstate="22023")

    params: list[str | bytes | None] = []
    for i in range(num_params):
        (plen,) = struct.unpack_from("!i", payload, offset)
        offset += 4
        if plen == -1:
            params.append(None)
        else:
            if not 0 <= plen <= len(payload) - offset:
                raise ParamDecodeError("invalid Bind parameter length", sqlstate="08P01")
            raw = payload[offset:offset + plen]
            offset += plen
            if not fmt_codes:
                fc = 0
            elif len(fmt_codes) == 1:
                fc = fmt_codes[0]
            elif i < len(fmt_codes):
                fc = fmt_codes[i]
            else:
                fc = 0

            oid = declared_oids[i] if i < len(declared_oids) else 0
            if fc == 0:
                if oid == OID_BYTEA:
                    params.append(_decode_text_bytea(raw))
                elif oid == 18:
                    if len(raw) != 1 or raw == b"\x00":
                        raise ParamDecodeError(
                            'text parameter for type "char" must be one non-NUL byte',
                            sqlstate="22P03",
                        )
                    params.append(raw.decode("latin-1"))
                else:
                    params.append(raw.decode("utf-8", errors="replace"))
            else:
                # Bug-5187: use the declared OID from the Parse message
                # to decode binary params, not a byte-length heuristic.
                params.append(_decode_binary_param(raw, oid or undeclared_oid))

    # The count is mandatory and the codes end the message, as in PostgreSQL.
    num_result_fmt = struct.unpack_from("!H", payload, offset)[0] if offset + 2 <= len(payload) else None
    if num_result_fmt is None or offset + 2 + 2 * num_result_fmt != len(payload):
        raise ParamDecodeError("invalid Bind result formats", sqlstate="08P01")
    result_format_codes = list(struct.unpack_from(f"!{num_result_fmt}H", payload, offset + 2))

    return portal_name, stmt_name, params, result_format_codes


# Bind and ParameterDescription carry an unsigned 16-bit parameter count.
MAX_BIND_PARAMETERS = (1 << 16) - 1


def parse_parse_message(payload: bytes) -> tuple[str, str, int, int]:
    """Parse a Parse ('P') message payload.

    Return the name, query, declared count and offset of the packed OIDs.
    The server admits both declared and inferred types before unpacking.

    Wire format: statement-name (C-string), query (C-string), int16
    parameter-type count, then that many int32 type OIDs. Clients such as
    pgJDBC declare the parameter types here (e.g. VARCHAR vs INT4); a count of
    0 means "let the server infer" (F-001-06).
    """
    first = payload.index(b"\x00")
    stmt_name = payload[:first].decode("utf-8", errors="replace")
    second = payload.index(b"\x00", first + 1)
    query = payload[first + 1:second].decode("utf-8", errors="replace")

    # The count is mandatory and the types end the message, as in PostgreSQL.
    offset = second + 1
    num_types = struct.unpack_from("!H", payload, offset)[0] if offset + 2 <= len(payload) else None
    offset += 2
    if num_types is None or offset + 4 * num_types != len(payload):
        raise ParamDecodeError("invalid Parse parameter types", sqlstate="08P01")
    return stmt_name, query, num_types, offset


# OID groups used by the gateway to decide how to emit a bound parameter
# (F-001-06). A parameter declared with a numeric OID may be inlined raw
# after strict validation; everything else (text, unknown OID 0, dates) is
# quoted as a string literal so type semantics survive.
NUMERIC_PARAM_OIDS = frozenset({
    OID_INT2, OID_INT4, OID_INT8,
    OID_FLOAT4, OID_FLOAT8, OID_NUMERIC,
    26,  # OID
})

# Wave C #6: OIDs the gateway can decode from PG BINARY wire format into an
# EXACT text value, with the exact byte width PostgreSQL uses. A binary payload
# of any other width (or an OID absent from this table AND not text-like) is
# refused as ``ParamDecodeError`` rather than guessed. NUMERIC uses its own
# base-10000 decoder. TIME/TIMETZ have no scalar binary decoder here.
_BINARY_FIXED_WIDTH = {
    OID_BOOL: 1,
    OID_INT2: 2,
    OID_INT4: 4, 26: 4,
    OID_INT8: 8,
    OID_FLOAT4: 4,
    OID_FLOAT8: 8,
    OID_DATE: 4,
    OID_TIMESTAMP: 8,
    OID_TIMESTAMPTZ: 8,
}

# Wave C #6: the full set of parameter type OIDs the gateway will terminate into
# a safe SQL literal (in either text or binary format). OID 0 (unspecified) is
# treated as a text literal — PostgreSQL infers its type in context. A non-zero
# OID outside this set is refused rather than mis-typed.
SUPPORTED_PARAM_OIDS = frozenset(
    {0, OID_NUMERIC, OID_TIME, OID_TIMETZ, OID_BYTEA, 18, 2950}
    | set(_TEXTLIKE_OIDS)
    | set(NUMERIC_PARAM_OIDS)
    | {OID_BOOL}
    | {OID_DATE, OID_TIMESTAMP, OID_TIMESTAMPTZ}
)

# Inference is narrower than an explicit client declaration: an advertised OID
# must work in both SQL literal termination and exact binary Bind decoding.
# NUMERIC has its own exact decoder. Internal "char" has a one-byte decoder;
# UUID (16-byte decoder) is honoured when declared but is not inferred.
INFERABLE_PARAM_OIDS = SUPPORTED_PARAM_OIDS.intersection(
    set(_BINARY_FIXED_WIDTH) | _TEXTLIKE_OIDS | {OID_NUMERIC, OID_BYTEA, 18}
)


def _decode_binary_param(data: bytes, oid: int = 0) -> str | bytes:
    """Decode a BINARY-format Bind parameter, keeping bytea as raw bytes.

    Wave C #6: strictly OID-driven and length-checked — NEVER a byte-length
    guess. A binary payload is decoded only when its declared OID has a known,
    lossless decoder AND the payload matches PostgreSQL's wire shape. An
    unknown/undeclared OID (including ``0``), an unsupported binary type,
    a wrong width, or invalid UTF-8 for text-like types raises
    :class:`ParamDecodeError` so the gateway emits a stable protocol error rather
    than a guessed value (a guess can silently corrupt a number).
    """
    n = len(data)

    if oid == OID_BYTEA:
        return data

    if oid == OID_NUMERIC:
        return _decode_numeric_binary(data)

    if oid == 2950:
        # PostgreSQL's uuid_send writes the 16 raw bytes, never text.
        if n != 16:
            raise ParamDecodeError(
                f"binary UUID parameter must be 16 bytes, got {n}", sqlstate="22P03",
            )
        return str(_uuid.UUID(bytes=data))

    if oid == 18:
        if n != 1 or data == b"\x00":
            raise ParamDecodeError(
                'binary parameter for type "char" must be one non-NUL byte',
                sqlstate="22P03",
            )
        return data.decode("latin-1")
    if oid in _TEXTLIKE_OIDS:
        # PostgreSQL text never contains a NUL byte (its text receive function
        # refuses one), so a NUL here means the bytes are not a text value.
        if b"\x00" in data:
            raise ParamDecodeError(
                f"binary parameter for type OID {oid} contains a NUL byte",
                sqlstate="22021",
            )
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ParamDecodeError(
                f"binary parameter for type OID {oid} is not valid UTF-8",
                sqlstate="22P03",
            ) from exc

    width = _BINARY_FIXED_WIDTH.get(oid)
    if width is None:
        raise ParamDecodeError(
            f"binary-format parameter with type OID {oid} is not supported; "
            "declare a supported scalar type or send the value in text format."
        )
    if n != width:
        raise ParamDecodeError(
            f"binary parameter for type OID {oid} has {n} byte(s), "
            f"expected {width}.",
            sqlstate="22P03",
        )

    if oid == OID_BOOL:
        return "true" if data[0] else "false"
    if oid == OID_INT2:
        return str(struct.unpack("!h", data)[0])
    if oid == OID_INT4:
        return str(struct.unpack("!i", data)[0])
    if oid == 26:  # PostgreSQL OID is an unsigned four-byte identifier.
        return str(struct.unpack("!I", data)[0])
    if oid == OID_INT8:
        return str(struct.unpack("!q", data)[0])
    if oid == OID_FLOAT4:
        return str(struct.unpack("!f", data)[0])
    if oid == OID_FLOAT8:
        return str(struct.unpack("!d", data)[0])
    # Bug-9452: 'infinity' / '-infinity' (the integer extremes) and any value
    # outside Python's year 1..9999 cannot be represented; refuse them with
    # a stable error rather than letting OverflowError drop the connection.
    from datetime import date, datetime, timedelta, timezone
    try:
        if oid == OID_DATE:
            return str(date(2000, 1, 1) + timedelta(days=struct.unpack("!i", data)[0]))
        # OID_TIMESTAMP / OID_TIMESTAMPTZ (8-byte microseconds since 2000-01-01).
        dt = datetime(2000, 1, 1) + timedelta(microseconds=struct.unpack("!q", data)[0])
    except (OverflowError, ValueError) as exc:
        raise ParamDecodeError(
            f"binary parameter for type OID {oid} is out of the supported "
            "date/time range (infinity is not supported)",
            sqlstate="22008",
        ) from exc
    if oid == OID_TIMESTAMPTZ:
        dt = dt.replace(tzinfo=timezone.utc)
    return str(dt)


def _decode_numeric_binary(data: bytes) -> str:
    """Decode PostgreSQL base-10000 NUMERIC words to exact decimal text."""
    if len(data) < 8:
        raise ParamDecodeError("binary NUMERIC has an incomplete header", sqlstate="22P03")
    ndigits, weight, sign, dscale = struct.unpack_from("!hhHh", data)
    if ndigits < 0 or dscale < 0 or len(data) != 8 + 2 * ndigits:
        raise ParamDecodeError("binary NUMERIC has an invalid length or scale", sqlstate="22P03")
    if sign == _NUMERIC_NAN and ndigits == 0:
        return "NaN"
    if sign not in (_NUMERIC_POS, _NUMERIC_NEG):
        raise ParamDecodeError("binary NUMERIC has an invalid sign", sqlstate="22P03")
    digits = struct.unpack_from(f"!{ndigits}h", data, 8) if ndigits else ()
    if any(digit < 0 or digit >= 10000 for digit in digits):
        raise ParamDecodeError("binary NUMERIC has an invalid digit", sqlstate="22P03")
    words = {weight - i: digit for i, digit in enumerate(digits)}
    fraction_words = (dscale + 3) // 4
    if any(position < -fraction_words and digit for position, digit in words.items()):
        raise ParamDecodeError("binary NUMERIC has digits beyond its scale", sqlstate="22P03")
    integer = "".join(f"{words.get(position, 0):04d}" for position in range(weight, -1, -1))
    integer = integer.lstrip("0") or "0"
    fractional = "".join(
        f"{words.get(position, 0):04d}" for position in range(-1, -fraction_words - 1, -1)
    )
    if any(digit != "0" for digit in fractional[dscale:]):
        raise ParamDecodeError("binary NUMERIC has digits beyond its scale", sqlstate="22P03")
    value = integer + ("." + fractional[:dscale] if dscale else "")
    return "-" + value if sign == _NUMERIC_NEG else value


# ---------------------------------------------------------------------------
# Startup parameter block helpers
# ---------------------------------------------------------------------------

# Bug-10539: the reported version and settings have one owner,
# ``pg_catalogue_layout`` (the generated PostgreSQL layout plus the
# Tessallite overlays), so the startup block, ``SHOW``, ``current_setting()``,
# ``pg_settings`` and ``version()`` cannot disagree.
_STARTUP_PARAMETER_NAMES = (
    "server_version", "server_version_num", "server_encoding", "client_encoding",
    "DateStyle", "integer_datetimes", "standard_conforming_strings", "TimeZone",
    "application_name", "default_transaction_read_only", "in_hot_standby",
)


def startup_parameters() -> list[tuple[str, str]]:
    return [(name, setting_value(name)) for name in _STARTUP_PARAMETER_NAMES]


def startup_sequence(pid: int = 1, secret: int = 0, *, application_name: str = "") -> bytes:
    """
    Returns the full byte sequence sent immediately after receiving a valid
    StartupMessage: AuthenticationOK, ParameterStatus blocks, BackendKeyData,
    ReadyForQuery. *secret* is the per-connection cancel key (F-001-12).
    """
    buf = authentication_ok()
    for name, value in startup_parameters():
        buf += parameter_status(name, application_name if name == "application_name" else value)
    buf += backend_key_data(pid, secret)
    buf += ready_for_query()
    return buf
