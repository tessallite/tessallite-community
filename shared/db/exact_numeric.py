"""NUMERIC storage for values that can arrive as binary floats."""

from decimal import Decimal

from sqlalchemy import Numeric
from sqlalchemy.types import TypeDecorator


class ExactNumeric(TypeDecorator):
    """Store a float as the number it shows: 0.01, not 0.0100000000000000002.

    The database driver expands a float to every digit of its binary value.
    Such a value reads back as a change nobody made.
    """

    impl = Numeric
    cache_ok = True

    @property
    def python_type(self):
        """Published values are checked against this type; a decorator has none of its own."""
        return Decimal

    def process_bind_param(self, value, dialect):
        return Decimal(float.__repr__(value)) if isinstance(value, float) else value
