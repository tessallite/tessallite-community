"""Declared period-key encodings of hierarchy levels (Bug-10719).

A modeller declares how a time-hierarchy level's key encodes the period of
the hierarchy's declared date. The declaration is trusted model semantics:
it is never inferred from a name, a data type, a description, sample values
or a calculated-field formula. Conformity of the data to the declaration is
the modeller's responsibility; health checks detect violations.

This module is the one owner of the encoding names, their period unit, their
key type and the exact key values of a Gregorian period.
"""
from __future__ import annotations

from typing import NamedTuple

from sqlglot import exp

from shared.connector_qualify import is_integer_type, is_text_type
from shared.semantic.sql_nodes import call, case_when_only, fragment, not_equal, render

_MONTH_ABBR_EN = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_MONTH_NAME_EN = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


class Encoding(NamedTuple):
    unit: str          # "month" | "year"
    value_type: str    # "integer" | "text"
    cyclic: bool       # True when the key needs the year level to identify a period


ENCODINGS: dict[str, Encoding] = {
    "year_month_integer": Encoding("month", "integer", False),
    "year_month_text_dash": Encoding("month", "text", False),
    "year_month_text_dash_unpadded": Encoding("month", "text", False),
    "year_month_text": Encoding("month", "text", False),
    "month_integer": Encoding("month", "integer", True),
    "month_text_padded": Encoding("month", "text", True),
    "month_text": Encoding("month", "text", True),
    "month_abbr_en": Encoding("month", "text", True),
    "month_name_en": Encoding("month", "text", True),
    "year_integer": Encoding("year", "integer", False),
    "year_text": Encoding("year", "text", False),
}

GREGORIAN_CALENDARS = frozenset({"standard", "gregorian"})


def is_known(encoding: object) -> bool:
    return isinstance(encoding, str) and encoding in ENCODINGS


def key_type_matches(encoding: str, data_type: object) -> bool:
    """The key attribute's declared data type can hold this encoding's values."""
    spec = ENCODINGS.get(encoding)
    if spec is None or not data_type:
        return False
    if spec.value_type == "text":
        return is_text_type(data_type)
    return is_integer_type(data_type)


def has_declared_date(date_config: object) -> bool:
    """The hierarchy names the date it is built on (``date_config`` source)."""
    return isinstance(date_config, dict) and bool(
        date_config.get("source_attribute_id") and date_config.get("source_attribute_source")
    )


def compatibility_error(
    encoding: str,
    *,
    time_unit: object,
    key_data_type: object,
    hierarchy_kind: object,
    calendar_type: object,
    date_config: object,
    defer_key_type: bool = False,
) -> str | None:
    """Why ``encoding`` cannot be declared on this level, or None.

    A staged import may defer an unresolved key type until source discovery.
    All other requirements, and any known key type, are checked immediately.
    """
    spec = ENCODINGS.get(encoding)
    if spec is None:
        return f"key_encoding must be one of {sorted(ENCODINGS)}; got {encoding!r}"
    if hierarchy_kind != "time":
        return "a key encoding is declared only on a time hierarchy"
    if str(calendar_type or "standard").lower() not in GREGORIAN_CALENDARS:
        return "a key encoding is supported only on a standard (Gregorian) calendar"
    if not has_declared_date(date_config):
        return "declare the date this hierarchy is built on before declaring a key encoding"
    if time_unit != spec.unit:
        return f"key encoding {encoding!r} needs a {spec.unit} level"
    if defer_key_type and key_data_type is None:
        return None
    if not key_type_matches(encoding, key_data_type):
        article = "an" if spec.value_type == "integer" else "a"
        return (
            f"key encoding {encoding!r} needs {article} {spec.value_type} key; "
            f"the key's type is {key_data_type!r}"
        )
    return None


def month_value(encoding: str, year: int, month: int) -> int | str:
    """The exact key of one Gregorian month under a month encoding."""
    if encoding == "year_month_integer":
        return year * 100 + month
    if encoding == "year_month_text_dash":
        return f"{year:04d}-{month:02d}"
    if encoding == "year_month_text_dash_unpadded":
        return f"{year:04d}-{month}"
    if encoding == "year_month_text":
        return f"{year:04d}{month:02d}"
    if encoding == "month_integer":
        return month
    if encoding == "month_text_padded":
        return f"{month:02d}"
    if encoding == "month_text":
        return str(month)
    if encoding == "month_abbr_en":
        return _MONTH_ABBR_EN[month - 1]
    if encoding == "month_name_en":
        return _MONTH_NAME_EN[month - 1]
    raise ValueError(f"{encoding!r} is not a month encoding")


def year_value(encoding: str, year: int) -> int | str:
    """The exact key of one Gregorian year under a year encoding."""
    if encoding == "year_integer":
        return year
    if encoding == "year_text":
        return f"{year:04d}"
    raise ValueError(f"{encoding!r} is not a year encoding")


def _literal(value: int | str) -> exp.Literal:
    return exp.Literal.number(value) if isinstance(value, int) else exp.Literal.string(value)


def _member_of(node: exp.Expression, values: list[exp.Expression]) -> exp.In:
    return exp.In(this=node, expressions=values)


def _substring(key: exp.Expression, start: int, length: int | None = None) -> exp.Substring:
    """``SUBSTRING(key FROM start [FOR length])``."""
    return exp.Substring(
        this=key.copy(), start=exp.Literal.number(start),
        length=exp.Literal.number(length) if length is not None else None,
    )


def month_identity_node(encoding: str, key: exp.Expression) -> exp.Expression | None:
    """The month of the year that a key of a declared month encoding names.

    A PostgreSQL expression over ``key``: the same value for the same month
    of every year, and NULL for a key that is not in the exact declared form,
    so such a member has no identity instead of a guessed one. Every accepted
    spelling comes from ``month_value``, the one definition of the formats. A
    year encoding names no month and returns None.
    """
    spec = ENCODINGS.get(encoding)
    if spec is None or spec.unit != "month":
        return None
    if spec.cyclic:
        months = [_literal(month_value(encoding, 2000, m)) for m in range(1, 13)]
        return case_when_only(_member_of(key.copy(), months), key.copy())
    if spec.value_type == "integer":
        def month() -> exp.Expression:
            return call("MOD", key.copy(), exp.Literal.number(100))
        in_range = exp.Between(this=key.copy(), low=exp.Literal.number(101), high=exp.Literal.number(999912))
        valid = exp.Between(this=month(), low=exp.Literal.number(1), high=exp.Literal.number(12))
        return case_when_only(exp.And(this=in_range, expression=valid), month())
    # Text forms: a four-digit year, then the month exactly as ``month_value``
    # writes it after the year (with its separator, when the form has one).
    suffixes = [_literal(str(month_value(encoding, 2000, m))[4:]) for m in range(1, 13)]
    condition: exp.Expression | None = None
    for position in range(1, 5):
        digit = _member_of(_substring(key, position, 1), [_literal(str(d)) for d in range(10)])
        condition = digit if condition is None else exp.And(this=condition, expression=digit)
    condition = exp.And(this=condition, expression=not_equal(
        _substring(key, 1, 4), exp.Literal.string("0000"), spelling="<>",
    ))
    condition = exp.And(this=condition, expression=_member_of(_substring(key, 5), suffixes))
    return case_when_only(condition, _substring(key, 5))


def month_identity_sql(encoding: str, key_sql: str) -> str | None:
    """``month_identity_node`` over the SQL text ``key_sql``, rendered."""
    node = month_identity_node(encoding, fragment(key_sql))
    return None if node is None else render(node)
