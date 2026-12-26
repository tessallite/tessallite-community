"""The default hierarchy of the Time group is the modeller's choice.

An OLAP client is told one default hierarchy for the ``[Time]`` group. It is
the time hierarchy the modeller marked as the model's default time hierarchy.
When the modeller has not chosen, it is the first date dimension (a single
date field) by name, and the answer does not depend on the order the model's
fields happen to arrive in.

Test escape: the default was ``time_dims[0]``, so no test could tell a rule
from an accident of list order. Guard: this module. Tier: T1.
"""
from __future__ import annotations

import random

import pytest

from src.dax import mdschema
from src.dax.cube_model import TIME_GROUP_UNIQUE_NAME, build_cube_dimensions


def _date(name: str) -> dict:
    return {"id": f"d-{name}", "name": name, "is_time_dim": True,
            "data_type": "date", "time_grain": "day"}


def _hierarchy(name: str, *, kind: str = "time", default: bool = False) -> dict:
    return {
        "id": f"h-{name}", "name": name, "dimension_kind": kind,
        "is_default_time": default,
        "levels": [
            {"name": "Year", "ordinal": 0, "key_attribute_id": f"{name}-y"},
            {"name": "Month", "ordinal": 1, "key_attribute_id": f"{name}-m"},
        ],
    }


def _time_default(dimensions: list[dict], hierarchies: list[dict]) -> str:
    cube = build_cube_dimensions(dimensions, hierarchies)
    rows = mdschema._rows_dimensions("m", cube, {})
    (time_row,) = [r for r in rows if r["DIMENSION_UNIQUE_NAME"] == TIME_GROUP_UNIQUE_NAME]
    return time_row["DEFAULT_HIERARCHY"]


_DATES = [_date("order_date"), _date("created_at"), _date("ship_date")]
_OTHER = [{"id": "d-country", "name": "country"}]


def test_the_modellers_chosen_time_hierarchy_is_the_default():
    hierarchies = [
        _hierarchy("Created Calendar"),
        _hierarchy("Order Fiscal", default=True),
        _hierarchy("Ship Calendar"),
    ]
    assert _time_default(_DATES + _OTHER, hierarchies) == "[Time].[Order Fiscal]"


@pytest.mark.parametrize("seed", range(5))
def test_without_a_choice_it_is_the_first_date_dimension_whatever_the_list_order(seed):
    dimensions = _DATES + _OTHER
    hierarchies = [_hierarchy("Aaa Calendar"), _hierarchy("Ship Calendar")]
    random.Random(seed).shuffle(dimensions)
    random.Random(seed).shuffle(hierarchies)
    # A date dimension, not a hierarchy, although a hierarchy sorts before it.
    assert _time_default(dimensions, hierarchies) == "[Time].[created_at]"


def test_a_group_of_hierarchies_only_falls_back_to_the_first_by_name():
    hierarchies = [_hierarchy("Ship Calendar"), _hierarchy("Order Calendar")]
    assert _time_default(_OTHER, hierarchies) == "[Time].[Order Calendar]"


def test_a_hierarchy_that_is_not_a_time_hierarchy_is_never_the_time_default():
    hierarchies = [
        _hierarchy("Geography", kind="geo", default=True),
        _hierarchy("Order Calendar"),
    ]
    assert _time_default(_DATES + _OTHER, hierarchies) == "[Time].[created_at]"
