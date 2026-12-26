"""Encode measure values and dimension members for the JSON boundary.

A result row reaches the API layer with whatever Python type the source driver
produced. For a ``NUMERIC``/``DECIMAL`` column — which is what a SUM over a
money or count column is on every supported source — that type is
``decimal.Decimal``, and pydantic's JSON mode serialises a ``Decimal`` as a
STRING.

The consequence is a wrong number with no error anywhere. The Excel add-in
writes the string into a cell, Excel stores it as TEXT, and a PivotTable over
that column COUNTS instead of summing. Measured live on the local stack
(``modely``, tenant admin)::

    base_amount        -> "180442041.28"     (string)
    transaction_count  -> "1.0E+5"           (string, scientific notation)
    unique_customers   -> 99993              (int -> already a JSON number)

The text form is not even stable between measures: ``str(Decimal)`` follows the
value's exponent, so one measure arrives as plain decimal text and the next in
scientific notation. Every consumer therefore has to GUESS which strings are
numbers, and each consumer guesses differently. This module removes the guess:
the producer names its own measure columns and types them.

The measure conversion applies only to named measure columns. Dimension members
keep their source values, using text for integers outside the JSON safe range.

Precision note. A non-integral ``Decimal`` is narrowed to an IEEE-754 double.
That is not a loss this boundary can avoid and not one the consumer could have
kept: JSON numbers are doubles to every JavaScript client, and an Excel cell
stores a double. An integral measure ``Decimal`` is emitted as a Python ``int``
and stays a JSON number.
"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Collection, Iterable

from shared.semantic.kpi_formatter import needs_string_serialization


def encode_dimension_values(
    rows: list[dict[str, Any]], dimension_names: Collection[str],
) -> list[dict[str, Any]]:
    """Keep whole-number member identities exact after a JavaScript JSON parse."""
    if not dimension_names:
        return rows
    encoded = []
    for row in rows:
        exact = {
            name: str(value)
            for name in dimension_names
            if type(value := row.get(name)) is int and needs_string_serialization(value)
        }
        encoded.append(row | exact if exact else row)
    return encoded


def decimal_result_columns(rows: list[dict[str, Any]], columns: list[str]) -> list[str]:
    """Identify exact decimals before JSON turns them into strings.

    Use returned values in source types, never aliases or the spelling of a
    string. Nulls and native numbers can accompany a decimal in a column.
    """
    decimal_columns = []
    for column in columns:
        values = (row.get(column) for row in rows)
        has_decimal = False
        for value in values:
            if isinstance(value, Decimal):
                has_decimal = True
            elif value is not None and type(value) not in (int, float):
                break
        else:
            if has_decimal:
                decimal_columns.append(column)
    return decimal_columns


def coerce_measure_value(value: Any) -> Any:
    """One measure cell, typed for the wire.

    ``Decimal`` becomes an ``int`` (when integral) or a ``float``. A non-finite
    value — ``Decimal('NaN')``, ``Decimal('Infinity')``, ``float('nan')`` —
    becomes ``None``: JSON has no literal for it, and emitting a bare ``NaN``
    token produces a body that ``JSON.parse`` rejects outright, which reaches
    the user as an unexplained failure rather than as an empty cell.

    Every other type is returned unchanged. ``bool`` is deliberately included in
    that set: it is an ``int`` subclass in Python, and a boolean measure must
    stay ``true``/``false`` rather than collapse to ``1``/``0``.
    """
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        # ``to_integral_value`` keeps arbitrary precision; ``==`` on Decimals is
        # exact, so this asks "is this a whole number?" without going through a
        # float first.
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def coerce_measure_values(
    rows: list[dict[str, Any]],
    measure_names: Iterable[str],
    *, unsafe_whole_numbers: dict[int, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Return ``rows`` with every named measure column typed for the wire.

    ``measure_names`` must come from the bound query's resolved measures — the
    same authority that names the columns in the response annotation — so the
    set of columns the annotation describes and the set this function types can
    never drift apart.
    """
    names = [n for n in measure_names if n]
    if not names or not rows:
        return rows
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(row)
            continue
        coerced = dict(row)
        for name in names:
            if name in coerced:
                original = coerced[name]
                converted = coerce_measure_value(original)
                # The converter emits an int for an exact integral Decimal.
                # Only native floats may use is_integer after conversion.
                if unsafe_whole_numbers is not None and (
                    type(converted) is int or isinstance(original, float) and original.is_integer()
                ) and needs_string_serialization(converted):
                    unsafe_whole_numbers.setdefault(len(out), []).append(name)
                coerced[name] = converted
        out.append(coerced)
    return out
