"""The orientation of a join whose ``join_type`` never declared one.

Contract: ``docs/architecture/architecture_join-orientation-and-cardinality.md``
(invariants 1-4).

An imported model can carry a join token that names a fan-out (``many_to_one``)
or a private label instead of an orientation. The import declares one, so the
same side of the join keeps its rows whichever end a query starts from.

* A recognised CARDINALITY token routes through ``split_join_token``: the many
  side is the preserved side (``many_to_one`` -> ``left``, ``one_to_many`` ->
  ``right``, ``one_to_one``/``many_to_many`` -> ``left``).
* Anything else unrecognised has no cardinality to infer from, so it takes
  :data:`UNRECOGNISED_TOKEN_JOIN_TYPE`, which is what ``join_keyword`` already
  renders for it.

``not is_orientation_declared(token)`` selects the tokens. It is the predicate
``pocket_population`` uses to refuse a plan, so a new spelling in the
vocabulary changes both together.
"""
from __future__ import annotations

from typing import Any

from shared.semantic.join_keyword import (
    is_orientation_declared,
    normalise_cardinality,
    split_join_token,
)

#: The orientation an unrecognised, non-cardinality token becomes. ``left`` is
#: not a guess: ``join_keyword`` already renders every unrecognised token as an
#: un-flipped ``LEFT JOIN`` (invariant 4), so this is the only value that
#: leaves the un-flipped rendering unchanged.
UNRECOGNISED_TOKEN_JOIN_TYPE = "left"


def resolves_no_fan_out(stored: Any) -> bool:
    """True when a stored ``cardinality`` value carries no usable fan-out.

    "No fan-out" is not "is null": an imported file can hold any text in this
    field. For a text the vocabulary rejects, ``edge_cardinality`` falls back to
    the ``join_type`` token, so declaring an orientation must also write the
    fan-out that token carried. Otherwise the join loses it, and
    ``field_compatibility`` stops refusing a path that counts rows twice.
    """
    return normalise_cardinality(stored) is None


def backfill_orientation(raw: Any) -> str | None:
    """The orientation token ``raw`` should become, or ``None`` to leave it.

    ``None`` means the join already declares an orientation, including a long
    spelling such as ``left_outer``.
    """
    if is_orientation_declared(raw):
        return None
    inferred, _cardinality = split_join_token(raw)
    return inferred or UNRECOGNISED_TOKEN_JOIN_TYPE
