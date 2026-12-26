"""Time hierarchy membership follows declared level keys."""
from types import SimpleNamespace as NS

import pytest

@pytest.mark.parametrize("identity, hierarchy_kind, expected", [
    ("posting-year", "time", {"posting-calendar"}),
    ("other-column", "time", set()),
    ("posting-year", "standard", set()),
])
def test_a_physical_level_key_carries_its_declared_time_hierarchy(identity, hierarchy_kind, expected):
    """Bug-10883: membership comes from the declared level key, for an ordinary
    column as for a calculated field; never from a name."""
    from src.rewrite.variant_date import dimension_hierarchy_ids

    dimension = NS(name="posting_year", source_column_id=identity,
                   user_defined_attribute_id=None, hierarchy_id=None)
    shape = NS(hierarchy_rows=[{
        "id": "posting-calendar", "name": "Posting calendar", "dimension_kind": hierarchy_kind,
        "levels": [{"id": "posting-level", "name": "Year", "ordinal": 0,
                    "key_attribute_source": "physical_column",
                    "key_attribute_id": "posting-year", "time_unit": "year"}],
    }])
    assert dimension_hierarchy_ids(
        dimension, shape.hierarchy_rows, time_only=True,
    ) == expected
