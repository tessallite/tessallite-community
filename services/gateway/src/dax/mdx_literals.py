"""Typed canonical SQL literals and correlated member predicates."""
from __future__ import annotations

import json
import re
from typing import Any, Callable
from shared.connector_qualify import quote_literal as _ql


_NUMERIC_LITERAL_RE = re.compile(r"^-?(\d+(\.\d+)?|\.\d+)\Z", re.ASCII)


_INTEGER_LITERAL_RE = re.compile(r"^-?\d+\Z", re.ASCII)


_INTEGER_TYPE_RE = re.compile(
    r"^(u?int(eger)?\d*|bigint|smallint|tinyint|byteint|long)\Z",
    re.ASCII,
)


def _is_integer_type(col_type: str | None) -> bool:
    """Return True for connector-native integer type spellings."""
    if not col_type:
        return False
    normalized = str(col_type).strip().lower()
    if "(" in normalized:
        normalized = normalized.split("(", 1)[0].strip()
    return bool(_INTEGER_TYPE_RE.match(normalized))


def _where_literal(value: Any, col_type: str | None) -> str:
    """Render a WHERE clause literal, emitting bare numerics for numeric columns.

    Bug-5558: BigQuery integer dimensions fail when a slicer value like
    ``2024`` is rendered as ``'2024'`` (STRING) against an INT64 column.
    When the dimension's ``data_type`` indicates a numeric family AND the
    value passes the strict numeric-literal validator, it is emitted bare.
    All other values (or unknown/text column types) use the safe
    single-quoted form with internal quote escaping.
    """
    from datetime import date, datetime, time
    from decimal import Decimal
    from uuid import UUID

    from shared.type_family import is_numeric as _is_numeric_type
    from shared.typed_member_ref import JSON_NULL_MEMBER, serialize_jsonb_value
    from src.dax.member_uname import CalculatedGroupKey

    if isinstance(value, CalculatedGroupKey):
        raise ValueError(
            f"Calculated group member '{value.name}' is not declared in this statement."
        )

    normalized_type = (col_type or "").strip().lower()
    if normalized_type == "jsonb":
        if value is None:
            return "NULL"
        if value is JSON_NULL_MEMBER:
            payload = "null"
        elif isinstance(value, Decimal):
            if not value.is_finite():
                raise TypeError("Non-finite Decimal is not a JSONB member value")
            payload = format(value, "f")
        elif isinstance(value, (str, bool, int, float, dict, list)):
            payload = serialize_jsonb_value(value)
        else:
            raise TypeError(
                f"Unsupported JSONB member predicate value type: {type(value).__qualname__}"
            )
        return f"{_ql('postgresql', payload)}::jsonb"
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, Decimal):
        if col_type and _is_numeric_type(col_type):
            return format(value, "f")
        raise TypeError(f"Decimal member key requires a numeric column, got {col_type!r}")
    if isinstance(value, (datetime, date, time)):
        return _ql("postgresql", value.isoformat())
    if isinstance(value, UUID):
        return _ql("postgresql", str(value))
    if isinstance(value, (dict, list)):
        if normalized_type != "jsonb":
            raise TypeError(
                f"Structured member key requires a JSONB column, got {col_type!r}"
            )
        payload = json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
        return f"{_ql('postgresql', payload)}::{normalized_type}"
    if col_type and _is_numeric_type(col_type) and isinstance(value, str) and _NUMERIC_LITERAL_RE.match(value):
        if _is_integer_type(col_type) and not _INTEGER_LITERAL_RE.match(value):
            raise ValueError(
                f"Invalid integer slicer literal {value!r} for {col_type} column"
            )
        return value
    if not isinstance(value, str):
        raise TypeError(f"Unsupported member predicate value type: {type(value).__qualname__}")
    # Bug-6074: render the string literal through the sanctioned dialect-correct
    # helper instead of hand-rolled ``''`` doubling. The gateway emits canonical
    # PostgreSQL SQL (the query-router re-parses as postgres and transpiles to
    # the source), so ``postgresql`` is the correct literal dialect here; the
    # helper keeps a client value (incl. a trailing backslash) contained on every
    # downstream dialect and removes the last hand-escaped path feeding the
    # calc-member re-query WHERE clause.
    return _ql("postgresql", value)


def _correlated_filter_sql(
    entry: dict[str, Any],
    quote_fn: Callable[[str], str],
    dim_types: dict[str, str],
) -> str:
    """Render one correlated selection as a predicate over the model fields.

    The text goes into the WHERE of the model query sent to the query router,
    exactly like the per-column lists; the gateway never addresses a source.
    """
    def _member_key(key: Any) -> Any:
        from shared.typed_member_ref import decode_member_key_token

        return decode_member_key_token(key) if isinstance(key, str) else key

    def _equals(dim: str, key: Any) -> str:
        key = _member_key(key)
        if key is None:
            return f"{quote_fn(dim)} IS NULL"
        return f"{quote_fn(dim)} = {_where_literal(key, dim_types.get(dim))}"

    def _differs(dim: str, key: Any) -> str:
        key = _member_key(key)
        if key is None:
            return f"{quote_fn(dim)} IS NOT NULL"
        return f"{quote_fn(dim)} IS NULL OR {quote_fn(dim)} <> {_where_literal(key, dim_types.get(dim))}"

    if "full_level" in entry:
        # The complete level contains the NULL member as well. Keep the level
        # in the governed bind even though its population limits no rows.
        level = quote_fn(entry["full_level"])
        return f"({level} IS NULL OR {level} IS NOT NULL)"

    if "not_any" in entry:
        # A row stays when it differs from every left-out member. An empty key
        # differs from a named member, so the empty member stays too.
        listed: dict[str, list[str]] = {}
        parts: list[str] = []
        for member in entry["not_any"]:
            if len(member) == 1 and _member_key(member[0][1]) is not None:
                dim, key = member[0]
                listed.setdefault(dim, []).append(_where_literal(_member_key(key), dim_types.get(dim)))
            else:
                parts.append("(" + " OR ".join(_differs(dim, key) for dim, key in member) + ")")
        parts[:0] = [
            f"({quote_fn(dim)} IS NULL OR {quote_fn(dim)} NOT IN ({', '.join(literals)}))"
            for dim, literals in listed.items()
        ]
        return " AND ".join(parts) or "1 = 1"

    if "any" in entry:
        # An All coordinate contributes no member condition to its alternative.
        if any(not alternative for alternative in entry["any"]):
            return "1 = 1"
        alternatives = [
            " AND ".join(_equals(dim, key) for dim, key in alternative)
            for alternative in entry["any"]
        ]
        if not alternatives:
            return "1 = 0"
        if len(alternatives) == 1:
            return alternatives[0]
        return "(" + " OR ".join(f"({text})" for text in alternatives) + ")"

    spec = entry["range"]
    dims: list[str] = list(spec["dims"])
    from shared.type_family import is_datetime as _is_datetime_type
    from shared.type_family import is_numeric as _is_numeric_type

    unordered = [] if spec.get("ordered") else [
        dim for dim in dims
        if not (
            _is_numeric_type(dim_types.get(dim))
            or _is_datetime_type(dim_types.get(dim))
        )
    ]
    if unordered:
        # A range across parent periods compares the level columns together,
        # which is the member order only when each column sorts in period
        # order. A numeric or date column does; a text column (month names,
        # 'Q1') has no declared order, so the range cannot be proven.
        raise ValueError(
            "The selected range runs across more than one parent period "
            f"({' / '.join(spec['start'])} to {' / '.join(spec['end'])}), and "
            f"the level field(s) {', '.join(repr(d) for d in unordered)} hold "
            "text keys with no declared period order. Select the periods "
            "individually, keep the range inside one parent period, or give "
            "these level keys a numeric or date type."
        )

    def _bound(keys: list[str], strict_op: str, inclusive_op: str) -> str:
        from shared.typed_member_ref import decode_member_key_token

        branches: list[str] = []
        for index, dim in enumerate(dims):
            op = inclusive_op if index == len(dims) - 1 else strict_op
            parts = [_equals(d, k) for d, k in zip(dims[:index], keys[:index])]
            bound = (decode_member_key_token(keys[index])
                     if isinstance(keys[index], str) else keys[index])
            parts.append(
                f"{quote_fn(dim)} {op} "
                f"{_where_literal(bound, dim_types.get(dim))}"
            )
            branches.append("(" + " AND ".join(parts) + ")")
        return "(" + " OR ".join(branches) + ")"

    return (
        "(" + _bound(list(spec["start"]), ">", ">=")
        + " AND " + _bound(
            list(spec["end"]), "<", "<" if spec.get("end_exclusive") else "<=",
        ) + ")"
    )
