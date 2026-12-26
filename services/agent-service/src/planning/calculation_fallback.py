"""The figures a declined calculation is made of, when it was only a column to show.

When the query router declines a calculated column, the same question is asked
again with that column replaced by the figures it is made of, each with the
aggregation the calculation asked it with. Every filter,
period, grouping, order and limit of the question is kept. There is no
fallback when the calculation decides which rows are shown or their rank: the
router's refusal then stands. Nothing here states or derives a figure.
"""
from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

NOTICE = (
    "The governed query service could not make this calculation. The Tessallite conversational agent is "
    "not allowed to calculate figures itself, because it could make mistakes. Here are the figures you "
    "can use to work out the calculation you asked for."
)


def with_calculation_notice(text: str, notice: str | None) -> str:
    """Keep the fixed disclosure outside generated prose and brand filtering."""
    if not notice:
        return text
    return f"{notice}\n\n{text.removeprefix(notice).lstrip()}"


def notice_with_reason(reason: str) -> str:
    """The fixed notice followed by the query service's own reason, unchanged."""
    return f"{NOTICE}\n\nThe query service answered: {reason}"


_AGGREGATIONS = frozenset({"sum", "avg", "min", "max", "count"})


def _terms_in(node: Any, known: dict[str, str], found: list[tuple[str | None, str]]) -> bool:
    """Collect the figures a calculation reads, each with the aggregation it is asked with.

    A measure named without an aggregation keeps the one it is defined with
    (None here). False when the calculation ranks rows (a window) or holds an
    aggregate of more than one plain measure: there is then no fallback.
    """
    if isinstance(node, dict):
        if "over" in node:
            return False
        fn, args = str(node.get("fn", "")).casefold(), node.get("args")
        if (fn in _AGGREGATIONS and set(node) == {"fn", "args"} and isinstance(args, list) and len(args) == 1
                and isinstance(args[0], dict) and set(args[0]) == {"field"}
                and (name := known.get(str(args[0]["field"]).casefold()))):
            if (fn, name) not in found:
                found.append((fn, name))
            return True
        if fn in _AGGREGATIONS or fn == "count_distinct":
            # An aggregate of anything but one measure (a calculation inside
            # it, a distinct count) cannot be asked again as its figures.
            return False
        name = known.get(str(node.get("field", "")).casefold()) if "field" in node else None
        if name and (None, name) not in found:
            found.append((None, name))
        return all(_terms_in(value, known, found) for value in node.values())
    if isinstance(node, list):
        return all(_terms_in(item, known, found) for item in node)
    return True


def parts_plan(plan: dict[str, Any], measure_names: Iterable[str]) -> dict[str, Any] | None:
    """The plan with its calculated columns replaced by the figures they read, or None."""
    query = plan.get("query")
    if not isinstance(query, dict):
        return None
    projections = query.get("projections") or []
    if not projections or query.get("outer") or query.get("result_filter"):
        return None
    aliases = {str(item.get("alias", "")).casefold() for item in projections}
    # A calculation that orders or filters the rows decides what is shown.
    if any(str(item.get("name", "")).casefold() in aliases for item in query.get("sort") or []):
        return None
    if any("left" in item or str(item.get("name", "")).casefold() in aliases
           for item in query.get("having") or []):
        return None
    known = {str(name).casefold(): str(name) for name in measure_names}
    terms: list[tuple[str | None, str]] = []
    if not _terms_in([item.get("expr") for item in projections], known, terms) or not terms:
        return None
    asked = list(query.get("measures") or [])
    # A figure keeps the aggregation the calculation asked it with. It is shown
    # under the measure's own name unless that name is already taken.
    taken = {str(name).casefold() for name in [*asked, *(n for agg, n in terms if agg is None)]}
    parts = []
    for agg, name in terms:
        if agg is None:
            continue
        alias = name if name.casefold() not in taken else f"{agg}_{name}"
        taken.add(alias.casefold())
        parts.append({"expr": {"fn": agg, "args": [{"field": name}]}, "alias": alias})
    corrected = copy.deepcopy(plan)
    corrected["query"]["measures"] = list(dict.fromkeys([*asked, *(n for agg, n in terms if agg is None)]))
    if parts:
        corrected["query"]["projections"] = parts
    else:
        del corrected["query"]["projections"]
    return corrected
