"""Bug-13187: a dimension's physical families are resolved once per deployed shape."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.semantic import fact_group_selection
from src.semantic.group_dimensions import group_time_level
from src.semantic.snapshot_resolver import DeployedShape

_DATES = 40


def _shape() -> DeployedShape:
    shape = DeployedShape(
        measures=[], dimensions=[], hidden_column_ids=set(),
        physical_columns_all=set(), physical_columns_visible=set(),
    )
    shape.tables_by_id = {"t-fact": {"id": "t-fact", "table_type": "fact"}}
    shape.columns_by_id = {
        f"c-{i}": {"id": f"c-{i}", "model_table_id": "t-fact"} for i in range(_DATES)
    }
    shape.dimensions = [
        SimpleNamespace(source_column_id=f"c-{i}", time_grain="day") for i in range(_DATES)
    ]
    return shape


def test_repeated_time_level_reads_resolve_each_dimension_once(monkeypatch):
    shape = _shape()
    group = {"id": "g", "table_bindings": [{"model_table_id": "t-fact"}]}
    calls = []
    resolve = fact_group_selection._column_family
    monkeypatch.setattr(
        fact_group_selection, "_column_family",
        lambda *a, **k: calls.append(1) or resolve(*a, **k),
    )
    levels = {group_time_level(shape, group, model_label="m") for _ in range(50)}
    assert levels == {group_time_level(shape, group, model_label="m")}
    assert len(calls) == _DATES


def test_a_refusal_is_raised_on_every_call():
    shape = _shape()
    broken = SimpleNamespace(source_column_id="c-missing")
    for _ in range(2):
        with pytest.raises(Exception, match="physical column is missing"):
            fact_group_selection._dimension_families(shape, broken, model_label="m")
