"""Lane 10 (owner decision 6): the glossary creator sends counts but no minimum,
maximum or example values for a tagged field to the language model."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.api.glossary import _attach_stats

pytestmark = pytest.mark.unit


def _stats():
    return SimpleNamespace(
        distinct_count=2, null_ratio=0.1, min_value="a@x.com", max_value="b@x.com",
        top_values=[{"value": "a@x.com"}, {"value": "b@x.com"}],
        sample_covers_table=True, distinct_count_estimated=None, last_error=None,
    )


def test_tagged_field_sends_counts_only():
    item: dict = {}
    _attach_stats(item, _stats(), reveal_values=False)
    assert item == {"distinct_count": 2, "null_ratio": 0.1}


def test_catalogue_estimate_supplies_examples_without_a_population_count():
    statistics = _stats()
    statistics.sample_covers_table = None
    statistics.distinct_count_estimated = True
    item = {}
    _attach_stats(item, statistics)
    assert "distinct_count" not in item
    assert item["sample_values"] == ["a@x.com", "b@x.com"]


def test_untagged_field_keeps_range_and_examples():
    item: dict = {}
    _attach_stats(item, _stats())
    assert item["min_value"] == "a@x.com" and item["max_value"] == "b@x.com"
    assert item["sample_values"] == ["a@x.com", "b@x.com"]


@pytest.mark.parametrize("error,expected", [
    (None, {"sample_values": ["a@x.com", "b@x.com"]}),
    ("Statistics probe timed out.", {}),
])
def test_partial_sample_supplies_examples_without_claiming_table_cardinality(error, expected):
    item = {}
    statistics = _stats()
    statistics.sample_covers_table = False
    statistics.last_error = error
    _attach_stats(item, statistics)
    assert item == expected
