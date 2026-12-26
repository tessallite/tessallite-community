"""Bug-10608: a time hierarchy hides only the attribute its level is keyed on.

Before the fix the gateway dropped every standalone dimension whose NAME equal
a visible time level's key attribute name. Column names are unique only per
table, so a same-named dimension on another table vanished from Excel's field
list.
"""
from __future__ import annotations

from src.dax import cube_model


def _calendar(key_id: str | None) -> dict:
    key = {"name": "created_at"}
    if key_id is not None:
        key["id"] = key_id
    return {
        "id": "hier-cal",
        "name": "Order Calendar",
        "dimension_kind": "time",
        "levels": [{"ordinal": 0, "name": "Day", "time_unit": "day", "key_attribute": key}],
    }


def _dim(dim_id: str, **ids) -> dict:
    return {"id": dim_id, "name": "created_at", "is_time_dim": False, **ids}


def _names(dims) -> list[str]:
    return [d["name"] for d in dims]


def test_same_name_dimension_on_another_table_is_kept():
    other_table_dim = _dim("dim-cust-created", source_column_id="col-customers-created_at")
    dims = cube_model.build_cube_dimensions([other_table_dim], [_calendar("col-orders-created_at")])
    assert "created_at" in _names(dims)


def test_level_key_dimension_is_still_suppressed_by_column_id():
    level_dim = _dim("dim-orders-created", source_column_id="col-orders-created_at")
    dims = cube_model.build_cube_dimensions([level_dim], [_calendar("col-orders-created_at")])
    assert "created_at" not in _names(dims)
    assert "Order Calendar" in _names(dims)


def test_level_key_dimension_is_suppressed_by_user_defined_attribute_id():
    level_dim = _dim(
        "dim-uda", user_defined_attribute_id="uda-1", source_column_id="col-orders-created_at",
    )
    dims = cube_model.build_cube_dimensions([level_dim], [_calendar("uda-1")])
    assert "created_at" not in _names(dims)


def test_without_ids_a_name_match_hides_nothing():
    # Bug-10628: a name never decides that a dimension is a level's attribute.
    dims = cube_model.build_cube_dimensions([_dim("dim-x")], [_calendar(None)])
    assert "created_at" in _names(dims)
