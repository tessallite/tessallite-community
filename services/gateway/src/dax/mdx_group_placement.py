"""Where a calculated group stands among the positions of an axis.

The group replaces one member of its field, so its positions follow the last
member below the same outer coordinates. The fields after it keep the order
their members have on the axis.
"""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter

from src.dax.member_uname import CalculatedGroupKey, parse_member_uname


def _member_ranks(positions: list[list[str]], index: int) -> dict[str, int]:
    """Rank of each member of one field in the order the axis shows it.

    Below one outer member only some members of the field may exist, so the
    order is put together from what every outer member shows.
    """
    graph: dict[str, set[str]] = {}
    last: dict[tuple[str, ...], str] = {}
    for position in positions:
        name, outer = position[index], tuple(position[:index])
        graph.setdefault(name, set())
        before = last.get(outer)
        if before is not None and before != name:
            graph[name].add(before)
        last[outer] = name
    try:
        ordered = list(TopologicalSorter(graph).static_order())
    except CycleError:  # each outer member has an order of its own
        ordered = list(graph)
    return {name: rank for rank, name in enumerate(ordered)}


def group_axis_order(positions: list[list[str]]) -> list[int]:
    """The order of *positions* (as indexes) with each group behind its field's members.

    A position is the unique names of its members. An axis of one field already
    has its groups in place.
    """
    keys = {name: parse_member_uname(name)[3] for position in positions for name in position}
    groups = list(dict.fromkeys(
        name for position in positions for name in position
        if keys[name] and isinstance(keys[name][-1], CalculatedGroupKey)
    ))
    first_group = [
        next((at for at, name in enumerate(position) if name in groups), None) for position in positions
    ]
    plain = [i for i, at in enumerate(first_group) if at is None]
    if not groups or not plain or len(positions[0]) < 2:
        return list(range(len(positions)))

    ranks = [_member_ranks([positions[i] for i in plain], at) for at in range(len(positions[0]))]
    last_below: dict[tuple, int] = {}
    for i in plain:
        for at, name in enumerate(positions[i]):
            for depth in range(len(keys[name]) + 1):
                last_below[tuple(positions[i][:at]), tuple(keys[name][:depth])] = i

    def anchor(i: int) -> int:
        at = first_group[i]
        ancestors = keys[positions[i][at]][:-1]
        return next((
            last_below[place] for depth in range(len(ancestors), -1, -1)
            if (place := (tuple(positions[i][:at]), tuple(ancestors[:depth]))) in last_below
        ), plain[-1])

    def rank(i: int) -> tuple:
        at = first_group[i]
        return -at, [
            (1, groups.index(name)) if name in groups else (0, ranks[index].get(name, len(plain)))
            for index, name in enumerate(positions[i][at:], start=at)
        ]

    behind: dict[int, list[int]] = {}
    for i, at in enumerate(first_group):
        if at is not None:
            behind.setdefault(anchor(i), []).append(i)
    return [j for i in plain for j in (i, *sorted(behind.get(i, ()), key=rank))]
