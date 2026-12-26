"""A part of a combined answer may come back in floating point (Bug-11343).

BigQuery returns the average of whole numbers as FLOAT64, Snowflake FLOAT and
Spark DOUBLE likewise. The combined answer stores each such figure as the
exact decimal of the float the source returned instead of refusing it.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from src.composition.row_aligned_contract import _numeric_value

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("value, stored", [
    (1.5, Decimal("1.5")), (0.1, Decimal("0.1")), (12, 12), (Decimal("2.25"), Decimal("2.25")), (None, None),
])
def test_a_figure_is_admitted_as_an_exact_number(value, stored):
    assert _numeric_value(value, "child row 0 numeric value") == stored


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True])
def test_a_value_that_is_not_a_finite_number_is_still_refused(value):
    with pytest.raises(Exception, match="finite number"):
        _numeric_value(value, "child row 0 numeric value")
