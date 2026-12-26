"""KPI value formatting engine.

Implements Sections 7.3 and 14.3 of the KPI requirements specification:
- Format tokens: currency, currency_k, percent, percent_decimal,
  decimal_0dp/1dp/2dp, integer, custom
- Locale-aware thousand separators
- K/M/B/T abbreviations for currency_k
- NULL display with configurable null_display_value
- Variance formatting with sign and pp suffix
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Optional

from shared.schemas.locale_codes import currency_prefix
from shared.schemas.measure_formats import (
    MEASURE_FORMAT_TOKENS,
    MEASURE_FORMAT_TO_MDX,
    MeasureFormatSection,
    custom_measure_format_sections,
    measure_worksheet_format,
    spreadsheet_literal as _spreadsheet_literal,
    spreadsheet_number_pattern as _spreadsheet_number,
    spreadsheet_format_section,
    spreadsheet_format_sections,
)
from shared.semantic.kpi_rowset import calculate_kpi_decimal

# KPI format tokens that show a money amount in the model's currency.
CURRENCY_FORMAT_TOKENS: frozenset[str] = frozenset({"currency", "currency_k"})


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FormattedValue:
    """Result of formatting a KPI value."""
    display: str          # formatted string for UI display


# Maximum safe integer for IEEE 754 double precision
_MAX_SAFE_INT = 2 ** 53


# ---------------------------------------------------------------------------
# Large number serialization (source profiling counts)
# ---------------------------------------------------------------------------

def needs_string_serialization(value: Optional[Decimal | int | float]) -> bool:
    """Return True if the value exceeds the safe integer range for JSON."""
    if value is None:
        return False
    if isinstance(value, Decimal):
        return value.is_finite() and (abs(value) >= _MAX_SAFE_INT or Decimal(str(float(value))) != value)
    if isinstance(value, int):
        return abs(value) >= _MAX_SAFE_INT
    return math.isfinite(value) and abs(value) >= _MAX_SAFE_INT


def value_str_if_needed(value: Optional[Decimal | int | float]) -> Optional[str]:
    """Return value_str if the value needs string serialization, else None."""
    if value is None or not needs_string_serialization(value):
        return None
    if isinstance(value, Decimal):
        return str(value)
    # Format as integer if it is one, otherwise as float
    if value == int(value):
        return str(int(value))
    return str(value)


def serialize_kpi_number(value: Decimal | int | float | None) -> int | float | str | None:
    """Keep ordinary JSON numbers; use exact text when their digits would change."""
    if isinstance(value, (Decimal, int)):
        if needs_string_serialization(value):
            return str(value)
        approximate = float(value)
        if Decimal(str(approximate)) != value:
            return str(value)
        return approximate if isinstance(value, Decimal) else value
    return value


# ---------------------------------------------------------------------------
# Format tokens
# ---------------------------------------------------------------------------

_DECIMAL_PLACES = {
    "decimal_0dp": 0,
    "decimal_1dp": 1,
    "decimal_2dp": 2,
    "integer": 0,
}
_DEFAULT_PLACES = _DECIMAL_PLACES["decimal_2dp"]
_PERCENT_PLACES = 1
_ABBREVIATED_PLACES = 1
_ABBREVIATIONS = ("", "K", "M", "B", "T")

_KPI_NUMBER_SPEC = r"(,?)\.([0-9]{1,2})([fFeEgG%])"
_CUSTOM_NUMBER_SPEC = re.compile(_KPI_NUMBER_SPEC)
_LEGACY_CUSTOM_NUMBER_SPEC = re.compile(r"([^{}]*)\{0?:" + _KPI_NUMBER_SPEC + r"\}([^{}]*)")
_MAX_CUSTOM_FORMAT_LENGTH = 128


def _kpi_custom_number_spec(pattern: str | None) -> tuple[str, str, str, str, str] | None:
    """Read one bounded number spec, including saved single-field formats."""
    if not isinstance(pattern, str) or len(pattern) > _MAX_CUSTOM_FORMAT_LENGTH:
        return None
    if match := _CUSTOM_NUMBER_SPEC.fullmatch(pattern):
        grouping, precision, style = match.groups()
        return "", grouping, precision, style, ""
    if match := _LEGACY_CUSTOM_NUMBER_SPEC.fullmatch(pattern):
        return match.groups()
    return None


def _normalize_spreadsheet_format(fmt_str: str) -> str:
    s = fmt_str.strip()
    return {"standard": "#,##0.00", "percent": "0.00%", "currency": "$#,##0.00"}.get(s.lower(), s)


def format_spreadsheet_number(v: Decimal | float, fmt_str: str) -> str | None:
    """Render the XMLA display value alongside the original format string."""
    number = v if isinstance(v, Decimal) else Decimal(str(v))
    if not number.is_finite():
        return None
    sections = spreadsheet_format_sections(_normalize_spreadsheet_format(fmt_str))
    if not sections:
        return None
    index = 2 if number.is_zero() and len(sections) >= 3 else int(number < 0 and len(sections) >= 2)
    if not sections[index].strip():
        index = 0
    section = spreadsheet_format_section(sections[index])
    magnitude = number.copy_abs() if index or number.is_zero() else number
    return _render_spreadsheet_number(magnitude, section) if section is not None else None


def _render_spreadsheet_number(number: Decimal, section: MeasureFormatSection) -> str:
    if section.decimal_places is None:
        return section.prefix
    grouping = "," if section.group_digits else ""
    percent = section.percent_suffix is not None
    if section.scale:
        sign, digits, exponent = number.as_tuple()
        number = Decimal((sign, digits, int(exponent) - 3 * section.scale))
    with localcontext(rounding=ROUND_HALF_UP):
        body = format(number, f"{grouping}.{section.decimal_places}{'%' if percent else 'f'}")
    if percent:
        body = body[:-1]
    if not section.show_leading_zero:
        if body.startswith("0."):
            body = body[1:]
        elif body.startswith("-0."):
            body = "-" + body[2:]
    suffix = section.suffix
    if section.percent_suffix is not None:
        suffix += "%" + section.percent_suffix
    return f"{section.prefix}{body}{suffix}"


def _measure_format(format_token: str) -> str | MeasureFormatSection | None:
    token = "decimal_2dp" if format_token == "decimal_2" else format_token
    if token in MEASURE_FORMAT_TOKENS:
        return token
    section = spreadsheet_format_section(_normalize_spreadsheet_format(format_token))
    return section if section and section.decimal_places is not None else None


def supports_measure_format(format_token: str | None) -> bool:
    """Whether a declared measure format can be used for a standalone display."""
    return (
        format_token in (None, "")
        or _measure_format(format_token) is not None
        or custom_measure_format_sections(format_token) is not None
    )


def measure_format_has_units(format_token: str) -> bool:
    """Whether a measure format applies currency or a literal unit label."""
    pattern = _measure_format(format_token)
    if isinstance(pattern, str):
        return pattern in CURRENCY_FORMAT_TOKENS
    if pattern is None:
        sections = custom_measure_format_sections(format_token)
        if not sections:
            return False
        pattern = sections[0]
    return bool((pattern.prefix + pattern.suffix + (pattern.percent_suffix or "")).strip())


def measure_spreadsheet_override(format_token: str) -> str | None:
    """Translate governed literal measure patterns to native worksheet formats.

    Built-in tokens use the worksheet client's existing format mapping.
    Unrenderable patterns retain Excel's general number display.
    """
    pattern = _measure_format(format_token)
    if isinstance(pattern, str):
        return None
    sections = custom_measure_format_sections(format_token)
    if sections is None:
        if pattern is None:
            return "General"
        sections = [pattern]
    return measure_worksheet_format(sections)


def plain_number_text(value: Decimal | int | float | str) -> str:
    """A round exact decimal's own digits: ``Decimal("1.0E+5")`` reads ``100000``.

    Any other value keeps its text; ``1E-400`` is not written out as 400 zeros.
    """
    if isinstance(value, Decimal) and value.is_finite() and (value.is_zero() or value.as_tuple().exponent > 0):
        return format(value, "f")
    return str(value)


def format_measure_value(
    value: Decimal | int | float | str,
    format_token: str | None,
    *,
    currency: str | None = None,
    currency_symbol: str = "",
) -> str:
    """Render the declared measure format, preserving the value when absent.

    Measure and KPI tokens have distinct display contracts, including their
    percentage precision. The measure definitions supply the pattern and the
    model's currency supplies the symbol and precision.
    """
    raw = plain_number_text(value)
    if not isinstance(format_token, str) or not format_token or isinstance(value, bool):
        return raw
    measure_format = _measure_format(format_token)
    if measure_format is None and custom_measure_format_sections(format_token) is None:
        return raw
    try:
        number = value if isinstance(value, Decimal) else Decimal(raw)
    except InvalidOperation:
        return raw
    if not number.is_finite():
        return raw
    if not isinstance(measure_format, str):
        formatted = format_spreadsheet_number(number, format_token)
        return raw if formatted is None else formatted
    with localcontext(rounding=ROUND_HALF_UP):
        if measure_format == "currency":
            display = format_value(
                number.copy_abs(), "currency", currency_symbol=currency_symbol, currency=currency,
            ).display
            sign = "-" if number.is_signed() else ""
            return f"{sign}{display}"
        pattern = MEASURE_FORMAT_TO_MDX[measure_format]
        places = len(pattern.partition(".")[2].rstrip("%"))
        style = "%" if pattern.endswith("%") else "f"
        return format(number, f",.{places}{style}")


def _abbreviation_scale(value: Decimal | int | float) -> int:
    magnitude = value.copy_abs() if isinstance(value, Decimal) else abs(value)
    return next(
        (scale for scale in range(len(_ABBREVIATIONS) - 1, 0, -1) if magnitude >= 1000**scale),
        0,
    )


def _spreadsheet_pattern(
    prefix: str, number: str, suffix: str, value: Decimal | int | float | None,
) -> str:
    positive = f"{prefix}{number}{suffix}"
    if prefix and value is not None and math.isfinite(value) and value < 0:
        return f"{positive};{prefix}-{number}{suffix}"
    return positive


def _custom_number_text(value: Decimal, grouping: str, precision: str, style: str) -> str:
    """The numeric core of a custom KPI format, without its literal text.

    The number is formatted by value, not by its decimal representation:
    ``Decimal("1E+2")`` displays as ``100`` does, and every zero as ``0``.
    """
    number: Decimal | float = value
    if value.is_zero():
        number = 0.0
    elif value.as_tuple().exponent > 0:
        number = Decimal(int(value))
    with localcontext(rounding=ROUND_HALF_UP):
        display = format(number, f"{grouping}.{precision}{style}")
    if style in "eEgG":
        if style in "gG":
            display = re.sub(r"(\.[0-9]*?[1-9])0+(?=[eE]|$)|\.0+(?=[eE]|$)", r"\1", display)
        display = re.sub(r"([eE][+-])([0-9])$", r"\g<1>0\2", display)
    return display


def _custom_spreadsheet_number(
    grouping: str, precision: str, style: str, value: Decimal | int | float | None,
) -> str:
    """The worksheet number pattern for one custom KPI number specification.

    General notation chooses fixed or scientific notation and its digits from
    the value, so the cell's pattern is derived from the rendered number. A
    worksheet pattern shows the exponent letter in upper case. Without a
    finite cell value there is no single equivalent, so the catalogue default
    is ``General`` inside the same literal text and unit.
    """
    if style not in "gG":
        scientific = style in "eE"
        number = _spreadsheet_number(int(precision), bool(grouping) and not scientific)
        return number + ("E+00" if scientific else "%" if style == "%" else "")
    if value is None:
        return "General"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if not number.is_finite():
        return "General"
    mantissa, exponent, _digits = _custom_number_text(
        number, grouping, precision, style,
    ).upper().partition("E")
    places = len(mantissa.partition(".")[2])
    if exponent:
        return _spreadsheet_number(places, False) + "E+00"
    return _spreadsheet_number(places, bool(grouping))


@dataclass(frozen=True)
class KpiPresentation:
    """KPI display settings shared by the scorecard and numeric XMLA cells."""

    token: str | None = None
    custom: str | None = None
    unit: str | None = None
    currency: str | None = None

    def render(self, value: Decimal | int | float | None, *, null_display_value: str = "N/A") -> str:
        return format_value(
            value, self.token, self.custom, null_display_value=null_display_value,
            unit_label=self.unit, currency=self.currency,
        ).display

    def spreadsheet_format(self, value: Decimal | int | float | None = None) -> str:
        """Return a numeric format. Abbreviation scale is selected per cell."""
        unit = f" {self.unit}" if self.unit else ""
        if self.token in CURRENCY_FORMAT_TOKENS:
            scale = (
                _abbreviation_scale(value)
                if self.token == "currency_k" and value is not None and math.isfinite(value)
                else 0
            )
            symbol, places = currency_prefix(self.currency)
            prefix = "$" if symbol == "$" else _spreadsheet_literal(symbol)
            number = _spreadsheet_number(_ABBREVIATED_PLACES if scale else places, scale=scale)
            suffix = _spreadsheet_literal(_ABBREVIATIONS[scale] + unit)
            return _spreadsheet_pattern(prefix, number, suffix, value)

        if self.token in {"percent", "percent_decimal"}:
            percent = "%" if self.token == "percent" else _spreadsheet_literal("%")
            return _spreadsheet_number(_PERCENT_PLACES) + percent + _spreadsheet_literal(unit)

        if self.token == "custom":
            spec = _kpi_custom_number_spec(self.custom)
            if spec is not None:
                before, grouping, precision, style, after = spec
                number = _custom_spreadsheet_number(grouping, precision, style, value)
                return _spreadsheet_pattern(
                    _spreadsheet_literal(before), number, _spreadsheet_literal(after + unit), value,
                )
        return _spreadsheet_number(_DECIMAL_PLACES.get(self.token, _DEFAULT_PLACES)) + _spreadsheet_literal(unit)


def format_value(
    value: Optional[Decimal | int | float],
    format_token: Optional[str] = None,
    format_custom: Optional[str] = None,
    null_display_value: str = "N/A",
    unit_label: Optional[str] = None,
    currency_symbol: str = "$",
    currency: Optional[str] = None,
) -> FormattedValue:
    """Format a KPI value according to the format token.

    Parameters
    ----------
    value : float | None
        The numeric value to format.
    format_token : str | None
        One of: currency, currency_k, percent, percent_decimal,
        decimal_0dp, decimal_1dp, decimal_2dp, integer, custom.
        If None, defaults to decimal_2dp.
    format_custom : str | None
        Bounded numeric format specification (e.g., ",.3f").
    null_display_value : str
        String to display when value is None.
    unit_label : str | None
        Unit suffix to append (e.g., "units", "hrs").
    currency_symbol : str
        Currency symbol for currency formats.
    currency : str | None
        The model's currency (ISO 4217, the ``locale.currency`` setting). When
        given it sets the symbol and decimal places of the currency formats.

    Returns
    -------
    FormattedValue
    """
    if value is None:
        return FormattedValue(display=null_display_value)

    if ((isinstance(value, Decimal) and not value.is_finite())
            or (isinstance(value, float) and not math.isfinite(value))):
        return FormattedValue(display=null_display_value)
    if isinstance(value, int):
        value = Decimal(value)
    elif isinstance(value, float):
        value = Decimal(str(value))
    token = format_token or "decimal_2dp"
    decimals = 2
    if currency:
        currency_symbol, decimals = currency_prefix(currency)

    with localcontext(rounding=ROUND_HALF_UP) as context:
        if token == "currency":
            result = f"{currency_symbol}{value:,.{decimals}f}"
        elif token == "currency_k":
            scale = _abbreviation_scale(value)
            if scale:
                context.prec = max(context.prec, len(value.as_tuple().digits))
                abbreviated = value.scaleb(-3 * scale)
                result = f"{currency_symbol}{abbreviated:,.{_ABBREVIATED_PLACES}f}{_ABBREVIATIONS[scale]}"
            else:
                result = f"{currency_symbol}{value:,.{decimals}f}"
        elif token == "percent":
            result = f"{value:,.{_PERCENT_PLACES}%}"
        elif token == "percent_decimal":
            result = f"{value:,.{_PERCENT_PLACES}f}%"
        elif token == "custom" and (spec := _kpi_custom_number_spec(format_custom)) is not None:
            before, grouping, precision, style, after = spec
            result = f"{before}{_custom_number_text(value, grouping, precision, style)}{after}"
        else:
            result = f"{value:,.{_DECIMAL_PLACES.get(token, _DEFAULT_PLACES)}f}"

    if unit_label:
        result = f"{result} {unit_label}"

    return FormattedValue(display=result)


# ---------------------------------------------------------------------------
# Variance formatting
# ---------------------------------------------------------------------------

def format_variance(
    value: Optional[Decimal | int | float],
    target: Optional[Decimal | int | float],
    format_token: Optional[str] = None,
    null_display_value: str = "N/A",
    currency_symbol: str = "$",
    direction: str = "higher_is_better",
    currency: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Format variance as both absolute and percentage.

    For lower_is_better the sign is inverted so that positive variance
    means "beating the goal" regardless of direction.

    Returns
    -------
    tuple[str | None, str | None]
        (formatted_absolute_variance, formatted_percentage_variance)
        Both include +/- sign. Percentage uses 'pp' suffix for percentage-
        point differences when the base KPI is percentage-formatted.
    """
    if value is None or target is None:
        return None, None

    if ((isinstance(value, Decimal) and not value.is_finite())
            or (isinstance(value, float) and not math.isfinite(value))):
        return None, None
    if ((isinstance(target, Decimal) and not target.is_finite())
            or (isinstance(target, float) and not math.isfinite(target))):
        return None, None

    value, target = Decimal(str(value)), Decimal(str(target))
    raw_variance = calculate_kpi_decimal("sub", value, target)
    decimals = 2
    if currency:
        currency_symbol, decimals = currency_prefix(currency)

    if direction == "closer_is_better":
        variance = raw_variance.copy_abs()
        sign = "±"
    else:
        variance = raw_variance.copy_negate() if direction == "lower_is_better" else raw_variance
        sign = "-" if variance < 0 else "+"
        variance = variance.copy_abs()

    with localcontext(rounding=ROUND_HALF_UP):
        if format_token in CURRENCY_FORMAT_TOKENS:
            formatted_abs = f"{sign}{currency_symbol}{variance:,.{decimals}f}"
        elif format_token == "percent":
            points = calculate_kpi_decimal("mul", variance, 100)
            formatted_abs = f"{sign}{points:,.1f}pp"
        elif format_token == "percent_decimal":
            formatted_abs = f"{sign}{variance:,.1f}pp"
        else:
            formatted_abs = f"{sign}{variance:,.2f}"

        if target == 0:
            return formatted_abs, None
        pct = calculate_kpi_decimal("mul", calculate_kpi_decimal("div", variance, target.copy_abs()), 100)
        return formatted_abs, f"{sign}{pct:,.1f}%"
