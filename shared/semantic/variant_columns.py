"""A time variant and the aggregate tables.

No time comparison is stored in an aggregate (Bug-11016): it is calculated
when it is read, from the members of a hierarchy level that the model's rows
define at that moment. A value frozen at build time under an earlier rule
would be another number.

What remains here is what the build and refresh paths need to keep that rule:

* ``is_variant``: the one question "is this measure a time variant";
* ``stored_variant_error``: the refusal every build path gives when a time
  variant reaches it;
* ``STORED_VARIANT_COLUMN_SQL`` and ``variant_stat_type``: an aggregate
  built before the rule can still hold a
  variant column. A refresh keeps the column, empty, until the aggregate is
  rebuilt. The query router calculates comparisons from base values, which
  an admitted aggregate or pocket can supply.
"""
from __future__ import annotations

from typing import Any

from shared.schemas.measure_kinds import is_time_variant

# What an existing aggregate's old variant column holds after a refresh: no
# value. It disappears at the next rebuild.
STORED_VARIANT_COLUMN_SQL = "CAST(NULL AS DECIMAL)"

is_variant = is_time_variant


def stored_variant_error(measure: Any) -> ValueError:
    """The refusal for a time variant that reaches an aggregate build."""
    return ValueError(
        f"time comparison {getattr(measure, 'variant_kind', None)!r} "
        f"({getattr(measure, 'name', '')!r}) is calculated when it is read and "
        f"is not stored in an aggregate"
    )


def variant_stat_type(measure: Any) -> str:
    return (measure.default_agg or "sum").lower()
