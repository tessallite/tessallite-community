"""Projection and join rules shared by drill authoring and execution."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any
from uuid import UUID

from shared.db.models import Dimension
from shared.semantic.field_compatibility import _dimension_table_ids, join_paths
from shared.semantic.join_keyword import edge_cardinality


def drill_dimensions_by_column(dimensions: Iterable[Dimension]) -> dict[UUID, list[Dimension]]:
    """Index dimensions in declaration order so the first admitted one wins."""
    by_column = defaultdict(list)
    for dimension in dimensions:
        if dimension.source_column_id is not None and dimension.name:
            by_column[dimension.source_column_id].append(dimension)
    return dict(by_column)


def _hop_cardinalities(start_table_id: UUID, path: list[Any]) -> set[str] | None:
    """Walk an ordered path from the measure, rejecting broken chains and loops."""
    cardinalities: set[str] = set()
    cursor = start_table_id
    visited = {cursor}
    for join in path:
        cardinality = edge_cardinality(join) or "unknown"
        if cursor == join.left_table_id:
            cursor = join.right_table_id
        elif cursor == join.right_table_id:
            cursor = join.left_table_id
            cardinality = {
                "many_to_one": "one_to_many",
                "one_to_many": "many_to_one",
            }.get(cardinality, cardinality)
        else:
            return None
        if cursor in visited:
            return None
        visited.add(cursor)
        cardinalities.add(cardinality)
    return cardinalities


def drill_path_cardinality(start_table_id: UUID, path: list[Any]) -> str:
    """Summarize the declared fan-out from the value table, in the order the path is walked."""
    if not path:
        return "none"
    hops = _hop_cardinalities(start_table_id, path)
    if hops == {"one_to_one"}:
        return "one-to-one"
    if hops and hops <= {"one_to_one", "many_to_one"}:
        return "many-to-one"
    if hops == {"one_to_many"}:
        return "one-to-many"
    return "mixed"


def drill_override_cardinality(value_table_id: UUID, source_path: list[Any]) -> str:
    """The stored path runs from the override back to the measure's table."""
    return drill_path_cardinality(value_table_id, list(reversed(source_path)))


def drill_path_keeps_rows(start_table_id: UUID, end_table_id: UUID, joins: list[Any]) -> bool:
    """A unique usable join path must preserve each contributing value row."""
    paths = join_paths(start_table_id, end_table_id, joins)
    return len(paths) == 1 and drill_path_cardinality(start_table_id, paths[0]) in {
        "none", "one-to-one", "many-to-one",
    }


def drill_dimension_keeps_rows(
    dimension: Any, value_table_id: UUID | None, columns: dict, attributes: dict, joins: list[Any],
) -> bool:
    if value_table_id is None or getattr(dimension, "is_invalid", False):
        return False
    table_ids = _dimension_table_ids(dimension, columns, attributes)
    return bool(table_ids) and all(drill_path_keeps_rows(value_table_id, tid, joins) for tid in table_ids)
