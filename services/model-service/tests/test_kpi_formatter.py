"""Unit tests for kpi_formatter.py (Phase 2 — KPI v2 formatting)."""
from __future__ import annotations

from decimal import Decimal

import pytest

from shared.semantic.kpi_formatter import (
    KpiPresentation,
    format_value,
    format_variance,
    needs_string_serialization,
    value_str_if_needed,
)

pytestmark = pytest.mark.unit


class TestFormatValue:
    def test_currency(self):
        result = format_value(1234.56, format_token="currency")
        assert result.display == "$1,234.56"

    def test_currency_negative(self):
        result = format_value(-1234.56, format_token="currency")
        assert result.display == "$-1,234.56"

    def test_currency_k_thousands(self):
        result = format_value(1500, format_token="currency_k")
        assert "K" in result.display
        assert "$" in result.display

    def test_currency_k_millions(self):
        result = format_value(2_500_000, format_token="currency_k")
        assert "M" in result.display

    def test_currency_k_billions(self):
        result = format_value(3_500_000_000, format_token="currency_k")
        assert "B" in result.display

    def test_currency_k_trillions(self):
        result = format_value(1_200_000_000_000, format_token="currency_k")
        assert "T" in result.display

    def test_currency_k_small_value(self):
        result = format_value(500, format_token="currency_k")
        assert result.display == "$500.00"
        assert "K" not in result.display

    def test_percent(self):
        """Value stored as decimal (0.452 = 45.2%)."""
        result = format_value(0.452, format_token="percent")
        assert result.display == "45.2%"

    def test_percent_decimal(self):
        """Value already in percentage form (45.2 = 45.2%)."""
        result = format_value(45.2, format_token="percent_decimal")
        assert result.display == "45.2%"

    def test_decimal_0dp(self):
        result = format_value(1234.567, format_token="decimal_0dp")
        assert result.display == "1,235"

    def test_decimal_1dp(self):
        result = format_value(1234.567, format_token="decimal_1dp")
        assert result.display == "1,234.6"

    def test_decimal_2dp(self):
        result = format_value(1234.567, format_token="decimal_2dp")
        assert result.display == "1,234.57"

    def test_integer(self):
        result = format_value(1234.9, format_token="integer")
        assert result.display == "1,235"

    @pytest.mark.parametrize("spec,expected", [
        (",.3f", "1,234.125"), ("{0:,.1f}/period", "1,234.1/period"),
    ])
    def test_custom_format(self, spec, expected):
        """Bare number specifications and saved numeric templates render safely (Bug-14204)."""
        assert format_value(Decimal("1234.125"), "custom", spec).display == expected

    @pytest.mark.parametrize("spec", ["{invalid}", "{0.real:.1f}", ".999f", "x" * 128 + "{:.1f}"])
    def test_custom_format_invalid(self, spec):
        """Only a bounded numeric specification can change the display (Bug-14204)."""
        assert format_value(Decimal("3.14"), "custom", spec).display == "3.14"

    @pytest.mark.parametrize("token,spec,value,expected", [
        ("integer", None, Decimal("2.5"), "3"),
        ("decimal_2dp", None, Decimal("-0.125"), "-0.13"),
        ("percent", None, 0.0125, "1.3%"),
        ("percent_decimal", None, Decimal("0.45"), "0.5%"),
        ("currency_k", None, Decimal("1250"), "$1.3K"),
        ("custom", ".1f", Decimal("-2.25"), "-2.3"),
    ])
    def test_rounds_ties_away_from_zero(self, token, spec, value, expected):
        """Halfway display values follow the same rounding as NUMERIC (Bug-14203)."""
        assert format_value(value, token, spec).display == expected

    def test_custom_format_non_string_degrades_gracefully(self):
        """Bug-7233: a malformed format_custom (non-string type) must not 500.

        Values outside the number-format grammar use the default display.
        """
        result = format_value(42.5, format_token="custom", format_custom=12345)
        assert result.display == "42.50"

    def test_custom_format_bool_degrades_gracefully(self):
        """Bug-7233: format_custom=True should not 500."""
        result = format_value(7.0, format_token="custom", format_custom=True)
        assert result.display == "7.00"

    def test_default_format(self):
        result = format_value(1234.567)
        assert result.display == "1,234.57"  # default is decimal_2dp

    def test_null_value(self):
        result = format_value(None)
        assert result.display == "N/A"

    def test_null_value_custom_display(self):
        result = format_value(None, null_display_value="-")
        assert result.display == "-"

    def test_nan_value(self):
        result = format_value(float("nan"))
        assert result.display == "N/A"

    def test_inf_value(self):
        result = format_value(float("inf"))
        assert result.display == "N/A"

    def test_unit_label(self):
        result = format_value(42, format_token="integer", unit_label="units")
        assert result.display == "42 units"

    def test_currency_symbol(self):
        result = format_value(100, format_token="currency", currency_symbol="EUR ")
        assert result.display.startswith("EUR ")

    @pytest.mark.parametrize("currency, expected", [
        ("EUR", "€1,500.00"),
        ("GBP", "£1,500.00"),
        ("CHF", "CHF 1,500.00"),
        ("JPY", "¥1,500"),
        (None, "$1,500.00"),
    ])
    def test_model_currency(self, currency, expected):
        """A money KPI follows the model's locale.currency (symbol and
        decimal places), like every other money value of the model."""
        assert format_value(1500, format_token="currency", currency=currency).display == expected

    def test_model_currency_variance(self):
        abs_var, _ = format_variance(110, 100, format_token="currency", currency="EUR")
        assert abs_var == "+€10.00"


class TestFormatVariance:
    def test_positive_variance_currency(self):
        abs_var, pct_var = format_variance(110, 100, format_token="currency")
        assert abs_var == "+$10.00"
        assert pct_var == "+10.0%"

    def test_negative_variance_currency(self):
        abs_var, pct_var = format_variance(90, 100, format_token="currency")
        assert abs_var == "-$10.00"
        assert pct_var == "-10.0%"

    def test_zero_variance(self):
        abs_var, pct_var = format_variance(100, 100)
        assert abs_var is not None
        assert "+0" in abs_var or "0.00" in abs_var
        assert pct_var == "+0.0%"

    def test_percent_variance_pp_suffix(self):
        abs_var, _ = format_variance(0.55, 0.50, format_token="percent")
        assert "pp" in abs_var  # percentage-point suffix

    def test_null_value(self):
        abs_var, pct_var = format_variance(None, 100)
        assert abs_var is None
        assert pct_var is None

    def test_null_target(self):
        abs_var, pct_var = format_variance(100, None)
        assert abs_var is None
        assert pct_var is None

    def test_zero_target(self):
        abs_var, pct_var = format_variance(100, 0)
        assert abs_var is not None
        assert pct_var is None  # can't compute percentage with zero target

    def test_lower_is_better_below_target_positive(self):
        """value=50, target=100, lower_is_better → variance should be positive (beating goal)."""
        abs_var, pct_var = format_variance(50, 100, direction="lower_is_better")
        assert abs_var is not None
        assert abs_var.startswith("+")

    def test_lower_is_better_above_target_negative(self):
        """value=150, target=100, lower_is_better → variance should be negative (missing goal)."""
        abs_var, pct_var = format_variance(150, 100, direction="lower_is_better")
        assert abs_var is not None
        assert abs_var.startswith("-")

    def test_closer_is_better_any_deviation_neutral(self):
        """F-017-07: closer_is_better has no beat/miss sign. A deviation in
        either direction is shown as a neutral '±' magnitude (distance from
        target), never a misleading minus on a green On Track card."""
        abs_over, pct_over = format_variance(120, 100, direction="closer_is_better")
        abs_under, pct_under = format_variance(80, 100, direction="closer_is_better")
        assert abs_over is not None and abs_over.startswith("±")
        assert abs_under is not None and abs_under.startswith("±")
        assert not abs_over.startswith("-") and not abs_under.startswith("-")
        # Equal distance either side of target formats identically.
        assert abs_over == abs_under
        assert pct_over == pct_under == "±20.0%"

    def test_closer_is_better_at_target_zero(self):
        """At target, deviation is zero (±0)."""
        abs_var, _ = format_variance(100, 100, direction="closer_is_better")
        assert abs_var is not None
        assert "0" in abs_var
        assert not abs_var.startswith("-")


@pytest.mark.parametrize("token,expected", [
    (None, "+0.00"), ("decimal_0dp", "+0.00"), ("decimal_1dp", "+0.00"),
    ("decimal_2dp", "+0.00"), ("integer", "+0.00"), ("custom", "+0.00"),
    ("currency", "+$0.00"), ("currency_k", "+$0.00"),
    ("percent", "+0.0pp"), ("percent_decimal", "+0.0pp"),
])
def test_at_target_lower_is_better_has_one_zero_sign(token, expected):
    """Bug-12662: exact equality is favourable zero, never '+-0'."""
    assert format_variance(Decimal("100"), Decimal("100"), token,
                           direction="lower_is_better") == (expected, "+0.0%")


def test_negative_zero_normalization_does_not_round_nonzero_variance():
    from decimal import localcontext
    with localcontext() as context:
        context.prec = 6
        absolute, percentage = format_variance(
            Decimal("100.000000000000000001"), Decimal("100"),
            direction="lower_is_better")
    assert absolute == "-0.00"
    assert percentage == "-0.0%"


class TestLargeNumberSerialization:
    def test_small_number_no_string(self):
        assert not needs_string_serialization(1000)
        assert value_str_if_needed(1000) is None

    def test_large_integer(self):
        large = 2**53 + 1
        assert needs_string_serialization(large)
        vs = value_str_if_needed(large)
        assert vs is not None
        assert isinstance(vs, str)

    def test_negative_large(self):
        large = -(2**53 + 1)
        assert needs_string_serialization(large)

    def test_exactly_at_boundary(self):
        at_boundary = float(2**53)
        assert needs_string_serialization(at_boundary)

    def test_below_boundary(self):
        below = float(2**53 - 1)
        assert not needs_string_serialization(below)

    def test_none_value(self):
        assert not needs_string_serialization(None)
        assert value_str_if_needed(None) is None


@pytest.mark.parametrize("value", [9007199254740993, Decimal("9007199254740993")])
@pytest.mark.parametrize("token,expected", [
    ("integer", "9,007,199,254,740,993"),
    ("decimal_2dp", "9,007,199,254,740,993.00"),
    ("currency", "$9,007,199,254,740,993.00"),
])
def test_exact_numeric_display_keeps_integer_digits(value, token, expected):
    """F11 / Bug-12397: integral formatting must not pass through binary64."""
    result = format_value(value, format_token=token)
    assert result.display == expected


@pytest.mark.parametrize("value,display,pattern", [
    (Decimal("12.3456"), "Reading: 12.3 kg", '"Reading: "0.0" kg"'),
    (Decimal("-12.3456"), "Reading: -12.3 kg", '"Reading: "0.0" kg";"Reading: "-0.0" kg"'),
    (Decimal("0.000"), "Reading: 0 kg", '"Reading: "0" kg"'),
    (Decimal("1E+2"), "Reading: 100 kg", '"Reading: "0" kg"'),
    (Decimal("1234567"), "Reading: 1.23e+06 kg", '"Reading: "0.00E+00" kg"'),
    (Decimal("-0.0000001234"), "Reading: -1.23e-07 kg",
     '"Reading: "0.00E+00" kg";"Reading: "-0.00E+00" kg"'),
    (2000, "Reading: 2e+03 kg", '"Reading: "0E+00" kg"'),
    (None, "N/A", '"Reading: "General" kg"'),
])
def test_general_notation_worksheet_format_matches_the_display(value, display, pattern):
    """The worksheet format keeps the precision, literal text and unit of the
    displayed value; without a cell value the field default keeps the text
    and unit around General (Bug-14203, Bug-14204, Bug-18508)."""
    presentation = KpiPresentation(token="custom", custom="Reading: {:.3g}", unit="kg")
    assert presentation.render(value) == display
    assert presentation.spreadsheet_format(value) == pattern


@pytest.mark.parametrize("custom,value,display,pattern", [
    ("{:,.6G} t", Decimal("1234.5"), "1,234.5 t", '#,##0.0" t"'),
    ("{:,.6G} t", Decimal("-4E+9"), "-4E+09 t", '0E+00" t"'),
    ("{:.2e}", Decimal("0"), "0.00e+00", "0.00E+00"),
    ("{:.2e}", Decimal("-0.000"), "0.00e+00", "0.00E+00"),
])
def test_custom_display_follows_the_value_not_its_decimal_form(custom, value, display, pattern):
    """Grouping, upper-case general notation and every zero give one display
    and its worksheet format, whatever exponent the decimal carries (Bug-18508)."""
    presentation = KpiPresentation(token="custom", custom=custom)
    assert presentation.render(value) == display
    assert presentation.spreadsheet_format(value) == pattern
