"""Numeric precision shared by connection probes and standalone test runners."""
from decimal import Decimal

#: Constitution 4.14: floating-point or differently accumulated numeric answers
#: may agree to 12 significant digits; exact types in exact operations stay exact.
SIGNIFICANT_DIGITS = 12


def significant(number: Decimal, digits: int = SIGNIFICANT_DIGITS) -> Decimal:
    exponent = number.adjusted() - digits + 1
    return number.quantize(Decimal(1).scaleb(exponent), rounding="ROUND_HALF_EVEN")
