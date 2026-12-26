"""Lane 4: mapping candidates for a shared dimension are ranked on data evidence only."""
from __future__ import annotations

import uuid

import pytest

from src.api import _conformed_candidates as lib

pytestmark = pytest.mark.unit


def _key(name, column, data_type="integer", level=None):
    return lib.KeyColumn(
        dimension_id=uuid.uuid4(), dimension_name=name, column_id=uuid.uuid4(),
        column_name=column, data_type=data_type, table_id=uuid.uuid4(), level_ordinal=level,
    )


def test_value_overlap_outranks_a_matching_name():
    reference = _key("Region", "region_id", level=1)
    alike_name = lib.assess(reference, _key("Region", "region_code", level=1))
    lib.measure_overlap(alike_name, 0, 3)
    real_match = lib.assess(reference, _key("Territory", "terr_key", data_type="bigint", level=1))
    lib.measure_overlap(real_match, 2, 2)

    ranked = lib.rank(reference, [alike_name, real_match])

    assert ranked[0] is real_match
    assert real_match.overlap == 1.0 and real_match.matched_values == 2
    assert alike_name.overlap == 0.0
    assert alike_name.name_hint is True and real_match.name_hint is False


def test_type_family_mismatch_ranks_last_and_level_breaks_ties():
    reference = _key("Customer", "customer_id", level=2)
    text_key = lib.assess(reference, _key("Customer name", "customer_name", data_type="varchar"))
    same_level = lib.assess(reference, _key("Client", "client_id", level=2))
    other_level = lib.assess(reference, _key("Account", "account_id", level=0))
    for candidate in (same_level, other_level):
        lib.measure_overlap(candidate, 2, 2)

    ranked = lib.rank(reference, [text_key, other_level, same_level])

    assert [c.key.dimension_name for c in ranked] == ["Client", "Account", "Customer name"]
    assert text_key.type_match is False and text_key.overlap is None
    assert same_level.level_match is True and other_level.level_match is False


def test_unmeasured_candidates_rank_ahead_of_observed_nonmatches():
    reference = _key("Customer", "customer_id")
    strong = lib.assess(reference, _key("Buyer", "buyer_id"))
    unmeasured = lib.assess(reference, _key("Other", "other_id"))
    nonmatch = lib.assess(reference, _key("Different", "different_id"))
    lib.measure_overlap(strong, matched=3, sampled=4)
    lib.measure_overlap(nonmatch, matched=0, sampled=4)

    assert lib.rank(reference, [nonmatch, unmeasured, strong]) == [strong, unmeasured, nonmatch]
