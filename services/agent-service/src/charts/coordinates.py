"""Numeric projections for chart coordinates."""
import math
from collections.abc import Iterable, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple


def plot_number(v: Any) -> float | None:
    """Project a returned number onto the chart's finite coordinate scale.

    Text is never a coordinate, even when it spells a number. An exact decimal
    the router sent as text is restored by ``restore_declared_decimals`` first.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float, Decimal)):
        return None
    try:
        number = float(v)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    if number == 0 and isinstance(v, Decimal) and v != 0:
        return None
    return number


class PieWeights(NamedTuple):
    weights: list[float | None]
    total: float
    faults: frozenset[str]


def pie_weights(values: Iterable[Any]) -> PieWeights:
    """Project pie weights and name every reason the pie cannot be drawn.

    A pie is drawable only when ``faults`` is empty: every weight is a
    coordinate (``unavailable``), none is negative (``negative``), and their
    total is above zero (``zero_total``) and finite (``nonfinite_total``);
    finite weights can still add up past the largest float.
    """
    weights = [plot_number(value) for value in values]
    drawable = [weight for weight in weights if weight is not None]
    total = sum(drawable)
    faults = set()
    if len(drawable) != len(weights):
        faults.add("unavailable")
    if any(weight < 0 for weight in drawable):
        faults.add("negative")
    if drawable and total == 0:
        faults.add("zero_total")
    if not math.isfinite(total):
        faults.add("nonfinite_total")
    return PieWeights(weights, total, frozenset(faults))


def restore_declared_decimals(
    columns: Sequence[str], rows: list[list[Any]], decimal_columns: Iterable[str] | None,
) -> list[list[Any]]:
    """Return rows whose router-declared exact decimals are Decimal again.

    The router names in ``decimal_columns`` the columns whose exact decimals
    crossed JSON as text. Any other text, however numeric it looks, stays text.
    """
    declared = set(decimal_columns or ())
    indices = [index for index, column in enumerate(columns) if column in declared]
    if not indices:
        return rows
    restored = []
    for row in rows:
        row = list(row)
        for index in indices:
            if index < len(row) and isinstance(row[index], str):
                try:
                    row[index] = Decimal(row[index])
                except InvalidOperation:
                    pass
        restored.append(row)
    return restored


def zero_based_line_bounds(values: Iterable[float]) -> tuple[float, float]:
    low = high = 0.0
    for value in values:
        low, high = min(low, value), max(high, value)
    return (low, high) if low != high else (0.0, 1.0)


def line_coordinate(value: float, bounds: tuple[float, float]) -> float:
    """Project a signed value to [0, 1], with zero at its own coordinate."""
    low, high = bounds
    span = high - low
    if not math.isfinite(span):
        # The endpoints are finite, but their difference can overflow.
        return (value / 2 - low / 2) / (high / 2 - low / 2)
    return (value - low) / span
