"""What the planner is told about figures that can be shown together.

The text is written from the query router's field list for the caller: which
measures can be shown with which fields, and which names stand for a field of
each line. Nothing here decides what a caller may see or what combines; the
router does, and the router answers every query.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from src.prompt.content import prompt_text

_PROMPT = json.loads(prompt_text("field_grouping.json"))


def _quoted(names: Iterable[Any]) -> str:
    """Each name as one quoted data item, whatever characters it holds."""
    return ", ".join(json.dumps(str(name)) for name in names)


def field_grouping_lines(grouping: Mapping[str, Any] | None, measure_names: Iterable[str]) -> list[str]:
    """The block for one model, or nothing when the caller sees one line and no shared field."""
    groups = list((grouping or {}).get("fact_groups") or [])
    conformed = list((grouping or {}).get("conformed_dimensions") or [])
    if not groups or (len(groups) == 1 and not conformed):
        return []
    names = {str(group["id"]): str(group["name"]) for group in groups}
    lines = [_PROMPT["heading"]]
    grouped_measures: set[str] = set()
    reach: dict[str, list[str]] = {}
    for group in groups:
        measures = [str(item["name"]) for item in group.get("measures") or []]
        fields = [str(item["name"]) for item in group.get("dimensions") or []]
        grouped_measures.update(name.casefold() for name in measures)
        for name in fields:
            reach.setdefault(name, []).append(str(group["name"]))
        lines.append(f"- {json.dumps(str(group['name']))}: measures {_quoted(measures)}; fields {_quoted(fields)}")
    if conformed:
        lines.append("Fields valid across them:")
        for dimension in conformed:
            parts = ", ".join(
                f"{json.dumps(names[str(binding['fact_group_id'])])}.{json.dumps(str(binding['dimension']['name']))}"
                for binding in dimension.get("bindings") or []
                if str(binding.get("fact_group_id")) in names
            )
            lines.append(f"- {json.dumps(str(dimension['name']))} = {parts}")
    elif len(groups) > 1:
        lines.append(_PROMPT["no_conformed"])
    shared = [
        json.dumps(name) + ("" if len(lines_reached) == len(groups) else f" (only {_quoted(lines_reached)})")
        for name, lines_reached in reach.items() if len(lines_reached) > 1
    ]
    if shared:
        lines.append(_PROMPT["shared"].format(fields=", ".join(shared)))
    composite = [name for name in measure_names if name.casefold() not in grouped_measures]
    if composite:
        lines.append(_PROMPT["composite"].format(measures=_quoted(composite)))
    return [*lines, *_PROMPT["rules"]]
