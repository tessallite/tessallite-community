"""The shared join-keyword contract.

The RENDER contract (which keyword each token produces, flipped and unflipped)
is exercised end-to-end through both builders in
``query-router/tests/test_bug_7775_outer_join_types.py`` and
``query-router/tests/test_join_traversal.py``. This
file covers the surface those cannot reach: the orientation/cardinality split.
"""
from __future__ import annotations

import pytest

from shared.semantic.join_keyword import (
    CANONICAL_JOIN_TYPES,
    is_orientation_declared,
    join_keyword,
    normalise_cardinality,
    split_join_token,
)
pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Orientation / cardinality split (contract invariant 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", CANONICAL_JOIN_TYPES)
def test_an_orientation_token_declares_no_cardinality(token):
    join_type, cardinality = split_join_token(token)
    assert join_type == token
    assert cardinality is None, (
        "an orientation token must not be read as a fan-out declaration"
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("left_outer", "left"),
        ("LEFT OUTER", "left"),
        ("right_outer", "right"),
        ("full outer", "full"),
        ("  Inner ", "inner"),
    ],
)
def test_long_spellings_fold_onto_the_canonical_four(raw, expected):
    join_type, cardinality = split_join_token(raw)
    assert (join_type, cardinality) == (expected, None)


@pytest.mark.parametrize(
    "raw,expected_join_type,expected_cardinality",
    [
        # The many side is the modeller's LEFT table -> preserve it with LEFT.
        ("many_to_one", "left", "many_to_one"),
        ("many-to-one", "left", "many_to_one"),
        # The many side is the modeller's RIGHT table -> preserve it with RIGHT.
        ("one_to_many", "right", "one_to_many"),
        ("one-to-many", "right", "one_to_many"),
        ("one_to_one", "left", "one_to_one"),
        ("many_to_many", "left", "many_to_many"),
    ],
)
def test_a_cardinality_token_is_moved_out_of_the_join_type_field(
    raw, expected_join_type, expected_cardinality
):
    """The whole point of the split: a fan-out label must never remain in the
    field that decides which rows survive."""
    join_type, cardinality = split_join_token(raw)
    assert cardinality == expected_cardinality
    assert join_type == expected_join_type
    assert join_type in CANONICAL_JOIN_TYPES


@pytest.mark.parametrize("raw", ["", None, "banana", "cross", "outer"])
def test_an_unclassifiable_token_yields_neither_field(raw):
    """The caller keeps its own default and the raw value is left for the
    renderer to coerce — never guessed at."""
    assert split_join_token(raw) == (None, None)


@pytest.mark.parametrize("raw", ["banana", "many_to_one", "", None, "outer"])
def test_normalise_cardinality_rejects_non_cardinalities(raw):
    if raw == "many_to_one":
        assert normalise_cardinality(raw) == "many_to_one"
    else:
        assert normalise_cardinality(raw) is None


def test_orientation_declared_matches_the_render_flip():
    """``is_orientation_declared`` must be true for exactly the tokens whose
    rendered keyword is independent of which side the traversal arrived from.

    These two are separate functions in separate consumers (the renderer, and
    the pocket row-population proof). A token one of them treats as declared
    while the other renders direction-dependently is a silent wrong-number
    hole, so the relationship is asserted rather than assumed.
    """
    for token in [
        "inner", "left", "right", "full",
        "left_outer", "right_outer", "full_outer",
        "many_to_one", "one_to_many", "banana", "", "outer",
    ]:
        declared = is_orientation_declared(token)
        unflipped = join_keyword(token, flipped=False)
        flipped = join_keyword(token, flipped=True)
        preserved_side_is_stable = (
            # Symmetric keywords preserve the same rows either way; LEFT/RIGHT
            # swap precisely so the same PHYSICAL relation stays preserved.
            unflipped == flipped
            if unflipped in ("INNER JOIN", "FULL OUTER JOIN")
            else {unflipped, flipped} == {"LEFT JOIN", "RIGHT JOIN"}
        )
        assert declared == preserved_side_is_stable, (
            f"{token!r}: is_orientation_declared={declared} but the renderer "
            f"emits {unflipped} / {flipped}"
        )
