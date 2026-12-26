"""The orientation an imported join gets when its token declares none."""
from __future__ import annotations

import pytest

from shared.semantic.join_keyword import (
    CANONICAL_JOIN_TYPES,
    CARDINALITY_TOKENS,
    ORIENTATION_TOKENS,
    is_orientation_declared,
    join_keyword,
    normalise_cardinality,
    split_join_token,
)
from shared.semantic.join_orientation_backfill import (
    UNRECOGNISED_TOKEN_JOIN_TYPE,
    backfill_orientation,
)

#: Every spelling the vocabulary knows plus the shapes real data has produced:
#: hyphenated YAML cardinalities, padded/mixed case, the deliberately
#: unmapped bare ``outer``, an importer's private label, and empty.
_ALL_TOKENS: tuple[str, ...] = tuple(
    sorted(ORIENTATION_TOKENS | CARDINALITY_TOKENS)
) + (
    "many-to-one",
    "one-to-many",
    "one-to-one",
    "many-to-many",
    " many_to_one ",
    "MANY_TO_ONE",
    " Left Outer ",
    "outer",
    "cross",
    "",
)

#: The ONLY cardinality whose backfill also moves the UN-FLIPPED rendering.
_UNFLIPPED_RENDERING_MOVES: frozenset[str] = frozenset({"one_to_many"})


class TestBackfillOrientation:
    @pytest.mark.parametrize("token", sorted(ORIENTATION_TOKENS))
    def test_declared_orientation_is_left_alone(self, token: str) -> None:
        """A row that already names which relation survives is not touched —
        including a long spelling. Canonicalising ``left_outer`` -> ``left``
        would move a snapshot value on a join whose orientation is not in
        question, which is a different change with its own blast radius."""
        assert backfill_orientation(token) is None

    @pytest.mark.parametrize("token", sorted(CARDINALITY_TOKENS))
    def test_cardinality_token_uses_the_0191_inference(self, token: str) -> None:
        """Derived from ``split_join_token``, not restated here, so the two
        backfills cannot disagree about what ``many_to_one`` means."""
        expected, _ = split_join_token(token)
        assert expected is not None
        assert backfill_orientation(token) == expected

    @pytest.mark.parametrize("token", ["outer", "cross", "", "gibberish", None])
    def test_unrecognised_token_takes_the_documented_fallback(self, token) -> None:
        assert backfill_orientation(token) == UNRECOGNISED_TOKEN_JOIN_TYPE

    def test_fallback_is_part_of_the_canonical_vocabulary(self) -> None:
        assert UNRECOGNISED_TOKEN_JOIN_TYPE in CANONICAL_JOIN_TYPES

    @pytest.mark.parametrize("token", _ALL_TOKENS)
    def test_unflipped_rendering_change_is_confined_to_one_to_many(
        self, token: str
    ) -> None:
        """Pin the blast radius over the WHOLE vocabulary, in BOTH directions.

        Every backfilled token must render the identical keyword for a
        conventionally-drawn (un-flipped) traversal — so a star schema
        traversed from the fact does not move at all — EXCEPT ``one_to_many``,
        whose many side is the modeller's RIGHT table and whose legacy
        un-flipped rendering was therefore preserving the wrong (one) side.

        Asserting the exception must CHANGE, rather than merely tolerating it,
        is what stops a future edit to the inference rule silently widening the
        set of joins whose served numbers move.
        """
        new = backfill_orientation(token)
        if new is None:
            return
        unchanged = join_keyword(token, flipped=False) == join_keyword(
            new, flipped=False
        )
        expected_to_change = normalise_cardinality(token) in _UNFLIPPED_RENDERING_MOVES
        assert unchanged is not expected_to_change, (
            f"{token!r} -> {new!r}: un-flipped rendering "
            f"{'unchanged' if unchanged else 'changed'}, which is not the "
            f"documented blast radius"
        )

    @pytest.mark.parametrize("token", _ALL_TOKENS)
    def test_result_always_declares_an_orientation(self, token: str) -> None:
        """After the backfill no row can still be refused by
        ``pocket_population``'s undeclared-edge check — that refusal is the
        entire reason this migration exists."""
        new = backfill_orientation(token)
        effective = token if new is None else new
        assert is_orientation_declared(effective)
