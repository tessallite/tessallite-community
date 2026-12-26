"""Versioned member-identity codec shared by gateway and query-router.

Ordinary strings retain the established member spelling. Ambiguous strings,
JSON values and exact scalars use a tagged grammar. Identity canonicalizes
numeric representations that compare equal in JSONB; callers keep original
values separately for display and source predicates.
"""
from __future__ import annotations

import base64
import json
from datetime import date, datetime, time
from decimal import Decimal
import re
from sys import get_int_max_str_digits
from typing import Any
from uuid import UUID

PREFIX = "~TessalliteKey:v1:~"
_NUMERIC_SPELLING = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_RESERVED_TEXT_KEYS = frozenset({"None", "null", "JSON_NULL_MEMBER",
                                 "True", "False", "true", "false"})


class JsonNullMemberKey:
    """Explicit JSON null member, distinct from SQL NULL (Python None)."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "JSON_NULL_MEMBER"


JSON_NULL_MEMBER = JsonNullMemberKey()


class UnsupportedMemberKeyType(TypeError):
    """A connector returned a member scalar outside the supported wire contract."""


def _decode_json_integer(token: str) -> int | Decimal:
    try:
        return int(token)
    except ValueError:
        # PostgreSQL JSONB can represent integers wider than Python permits
        # in decimal string conversions. Decimal retains the exact digits.
        return Decimal(token)


def decode_jsonb_source_value(value: Any) -> Any:
    """Decode asyncpg JSONB text without conflating JSON null and SQL NULL.

    asyncpg's default JSON codec returns raw JSON text (including "null"); SQL
    NULL remains Python None. This request-boundary decoder avoids a global codec.
    """
    if not isinstance(value, str):
        return value
    try:
        # Preserve exact JSONB decimal tokens for identity and predicates.
        decoded = json.loads(value, parse_float=Decimal, parse_int=_decode_json_integer)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise UnsupportedMemberKeyType("Invalid JSONB text returned by source") from exc
    return JSON_NULL_MEMBER if decoded is None else decoded


def decode_member_source_value(value: Any, data_type: str | None) -> Any:
    """Restore a raw result key by declared type, never by its text shape.

    JSONB text is decoded exactly once at the transport boundary. Values read
    from a member reference are already typed and must not enter this decoder.
    Other native scalars pass through; JSON strings regain their declared type.
    """
    from shared.type_family import is_boolean, is_numeric, temporal_kind

    declared = re.sub(r"\([^)]*\)", "", str(data_type or "")).strip().casefold()
    if declared == "jsonb":
        return decode_jsonb_source_value(value)
    if not isinstance(value, str):
        return value
    kind = temporal_kind(data_type)
    try:
        if kind in {"timestamp", "datetime"}:
            return datetime.fromisoformat(value)
        if kind == "date":
            return date.fromisoformat(value)
        if kind == "time":
            return time.fromisoformat(value)
        if declared == "uuid":
            return UUID(value)
        if is_numeric(declared):
            if "int" in declared:
                return int(value)
            if declared.startswith(("float", "double", "real")):
                return float(value)
            return Decimal(value)
        if is_boolean(declared):
            if value.casefold() in {"true", "false"}:
                return value.casefold() == "true"
            raise ValueError("Expected a boolean")
    except (ValueError, ArithmeticError) as exc:
        if kind is not None:
            # Existing XMLA date levels allow text sentinels such as "unknown";
            # retain their text identity instead of inventing a temporal key.
            return value
        raise UnsupportedMemberKeyType(
            f"Invalid member key for declared type {data_type!r}"
        ) from exc
    return value


def serialize_jsonb_value(value: Any) -> str:
    '''Serialize native JSON/JSONB values without losing Decimal precision.'''
    import math

    def emit(item: Any) -> str:
        if item is None or item is JSON_NULL_MEMBER:
            return "null"
        if item is True:
            return "true"
        if item is False:
            return "false"
        if isinstance(item, int):
            return str(item)
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise UnsupportedMemberKeyType("JSONB numbers must be finite")
            return str(item)
        if isinstance(item, float):
            if not math.isfinite(item):
                raise UnsupportedMemberKeyType("JSONB numbers must be finite")
            return json.dumps(item, allow_nan=False)
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, list):
            return "[" + ",".join(emit(part) for part in item) + "]"
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise UnsupportedMemberKeyType("JSONB object keys must be strings")
            return "{" + ",".join(
                json.dumps(key, ensure_ascii=False) + ":" + emit(item[key])
                for key in sorted(item)
            ) + "}"
        raise UnsupportedMemberKeyType(
            f"Unsupported JSONB value type: {type(item).__qualname__}"
        )

    return emit(value)


def _canonical_identity_number(value: Decimal) -> Any:
    if value.is_zero():
        return 0
    sign, digits, exponent = value.as_tuple()
    digits = list(digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    normalized = Decimal((sign, tuple(digits), exponent))
    digit_limit = get_int_max_str_digits()
    if digit_limit and normalized.adjusted() >= digit_limit:
        return normalized
    return int(normalized) if normalized == normalized.to_integral_value() else normalized


def canonical_jsonb_identity_value(value: Any) -> Any:
    """Canonicalize JSONB identity numbers; leave source values untouched."""
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return _canonical_identity_number(value)
    if isinstance(value, float):
        return _canonical_identity_number(Decimal(str(value)))
    if isinstance(value, list):
        return [canonical_jsonb_identity_value(part) for part in value]
    if isinstance(value, dict):
        return {key: canonical_jsonb_identity_value(part) for key, part in value.items()}
    return value


def encode_member_key_token(
    value: Any, *, for_unique_name: bool = False, force_typed: bool = False,
) -> str:
    """Encode a v1 key, reserving legacy collisions in published unique names.

    Force a type tag when an MDX string literal must safely carry arbitrary text.
    """
    if value is JSON_NULL_MEMBER:
        tag, payload = "j", None
    elif isinstance(value, str):
        # JSONB can contain both a text key and a non-text key that
        # legacy clients spell alike. Reserve those spellings up front so
        # discovery and Execute agree without inspecting other members.
        legacy_collision = for_unique_name and (
            value in _RESERVED_TEXT_KEYS or value.startswith(("[", "{"))
            or _NUMERIC_SPELLING.fullmatch(value) is not None
        )
        if (
            not (force_typed or legacy_collision)
            and value not in ("", "(blank)")
            and not value.startswith(PREFIX)
        ):
            return value
        tag, payload = "s", value
    elif value is None:
        tag, payload = "n", None
    elif isinstance(value, bool):
        tag, payload = "b", value
    elif isinstance(value, int):
        tag, payload = "i", value
    elif isinstance(value, float):
        tag, payload = "f", value
    elif isinstance(value, Decimal):
        tag, payload = "m", str(value)
    elif isinstance(value, datetime):
        tag, payload = "t", value.isoformat()
    elif isinstance(value, date):
        tag, payload = "d", value.isoformat()
    elif isinstance(value, time):
        tag, payload = "h", value.isoformat()
    elif isinstance(value, UUID):
        tag, payload = "u", str(value)
    elif isinstance(value, (list, dict)):
        tag, payload = "j", value
    else:
        raise UnsupportedMemberKeyType(
            f"Unsupported member key type: {type(value).__module__}.{type(value).__qualname__}"
        )
    try:
        raw = serialize_jsonb_value(payload).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise UnsupportedMemberKeyType(
            f"Member key payload is not supported by v1: {type(value).__qualname__}"
        ) from exc
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{PREFIX}{tag}:{token}"


def encode_jsonb_member_key_token(value: Any, *, for_unique_name: bool = False) -> str:
    """Encode JSONB identity under PostgreSQL numeric equality semantics.

    Equivalent JSONB numbers share identity recursively. The caller retains the
    original value for display and source predicates; SQL NULL stays distinct.
    """
    return encode_member_key_token(
        canonical_jsonb_identity_value(value), for_unique_name=for_unique_name,
    )


def is_all_member_token(token: Any) -> bool:
    """Recognize the two bare spellings of the synthetic All member."""
    return isinstance(token, str) and token.strip().lower() in ("all", "(all)")


def flat_member_name_tail(value: Any, *, jsonb_member: bool = False) -> str:
    """Build the shared key segment for a published flat member unique name."""
    if is_all_member_token(value):
        # A real key with this spelling uses the data-member grammar.
        return f"&[{value}]"
    if jsonb_member or isinstance(value, (Decimal, list, dict)):
        value = canonical_jsonb_identity_value(value)
    # The SSAS-compatible name form: an ordinary text key is published as
    # written (``[Dim].[Hier].[Berlin]``), so Excel filter, slicer and group
    # selections and saved workbooks keep the names clients already hold.
    # Reserved text spellings and non-text keys carry an explicit type tag.
    return f"[{encode_member_key_token(value, for_unique_name=True).replace(']', ']]')}]"


def decode_member_key_token(token: str) -> Any:
    """Decode current/legacy v1 bodies; ordinary pre-codec strings pass through."""
    if not token.startswith(PREFIX):
        return token
    tag, sep, encoded = token[len(PREFIX):].partition(":")
    if not sep or tag not in {"s", "n", "b", "i", "f", "j", "m", "d", "t", "h", "u"}:
        return token
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        value = json.loads(raw, parse_float=Decimal, parse_int=_decode_json_integer)
        if tag == "m":
            return Decimal(value)
        if tag == "f":
            return float(value)
        if tag == "d":
            return date.fromisoformat(value)
        if tag == "t":
            return datetime.fromisoformat(value)
        if tag == "h":
            return time.fromisoformat(value)
        if tag == "u":
            return UUID(value) if isinstance(value, str) else token
        if tag == "j" and value is None:
            return JSON_NULL_MEMBER
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return token
    return value
