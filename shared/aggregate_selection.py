"""Shared aggregate layout comparisons and serving order.

The query router ranks matching aggregates in this order. The optimizer uses
the same order in its route-time estimates. An aggregate is a model object
with no persona, so persona never enters the order. Lower sorts first:

1. fewer grain dimensions beyond the ones the query requires;
2. the most recently refreshed;
3. the smallest aggregate id, so equal duplicates always resolve the same way.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from datetime import datetime
from typing import Any


def canonical(names: Iterable[str], name_to_canonical: Mapping[str, str]) -> set[str]:
    """Names mapped to their canonical dimension (two names of one dimension match)."""
    return {name_to_canonical.get(n, n) for n in names}


def grain_covers(
    required_grain: Iterable[str],
    aggregate_grain: Iterable[str],
    name_to_canonical: Mapping[str, str],
) -> bool:
    """Every required dimension is physically in the aggregate grain.

    A coarser hierarchy level is never derived from a finer one: the level's
    own column must be in the grain.
    """
    return canonical(required_grain, name_to_canonical) <= canonical(
        aggregate_grain, name_to_canonical
    )


def statistics_cover(
    stored: Set[tuple[str, str]] | None,
    requested: Set[tuple[str, str]] | None,
    *,
    same_grain: bool,
) -> bool:
    """Compare physical statistics for a layout estimate or build deduplication."""
    if requested is None:
        return True  # Older workload records only carry measure names.
    if stored is None:
        return False
    return all(
        ((name, stat) in stored and (stat != "avg" or same_grain))
        or (stat == "avg" and {(name, "sum"), (name, "count")} <= stored)
        for name, stat in requested
    )


def extra_dimensions(
    required_grain: Iterable[str],
    aggregate_grain: Iterable[str],
    name_to_canonical: Mapping[str, str],
) -> int:
    """Grain dimensions of the aggregate beyond the required ones."""
    return len(canonical(aggregate_grain, name_to_canonical)) - len(
        canonical(required_grain, name_to_canonical)
    )


def selection_key(
    *,
    extra_dimension_count: int,
    last_refreshed_at: datetime | None,
    aggregate_id: Any,
) -> tuple:
    """Sort key of a matching aggregate; the smallest key serves."""
    return (
        extra_dimension_count,
        -(last_refreshed_at.timestamp() if last_refreshed_at else 0),
        str(aggregate_id),
    )
