"""Fields of a plan that only some of its lines of figures reach.

A question can use figures of several lines of a model (fact groups). A field
it is grouped or filtered by, a period included, then has to be one that every
one of those lines reaches. Which fields those are is read from the query
router's own grouping of the caller's fields; nothing is decided here. The
result is advice for one corrected plan: the router still answers the query
and still refuses what does not go together.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from src.prompt.content import prompt_text
from src.tools.spec import QueryToolCall

_FEEDBACK = json.loads(prompt_text("shared_fields.json"))


def _names(items: Any) -> list[str]:
    return [str(item["name"]) for item in items or [] if isinstance(item, Mapping) and item.get("name")]


def unshared_field_feedback(
    call: QueryToolCall, grouping: Mapping[str, Any] | None,
) -> str | None:
    """What the planner is told when its plan mixes lines by a field not all of them reach, or None."""
    groups = list((grouping or {}).get("fact_groups") or [])
    if len(groups) < 2:
        return None
    asked = {name.casefold() for name in call.measures}
    for ref in [*call.projection_refs, *call.having_refs]:
        asked.update(name.casefold() for name in ref.base_fields)
    # The lines of the question: each one that alone holds one of its figures.
    holders: dict[str, list[int]] = {}
    for index, group in enumerate(groups):
        for name in _names(group.get("measures")):
            holders.setdefault(name.casefold(), []).append(index)
    lines = sorted({held[0] for name in asked if len(held := holders.get(name, [])) == 1})
    if len(lines) < 2:
        return None
    reach = [{name.casefold(): name for name in _names(groups[index].get("dimensions"))} for index in lines]
    line_ids = {str(groups[index].get("id")) for index in lines}
    shared = {key: name for key, name in reach[0].items() if all(key in fields for fields in reach)}
    for dimension in (grouping or {}).get("conformed_dimensions") or []:
        bound = {str(binding.get("fact_group_id")) for binding in dimension.get("bindings") or []}
        if line_ids <= bound and dimension.get("name"):
            shared[str(dimension["name"]).casefold()] = str(dimension["name"])
    # Every field some line of the model reaches; another name is not judged here.
    known = {name.casefold() for group in groups for name in _names(group.get("dimensions"))}
    dimensions = call.dimension_refs or []
    used = [name for ref in [*dimensions, *call.where_refs] for name in ref.base_fields]
    used.extend(_names(call.where))
    # Outer sorts refer only to result columns. Inner sorts can also name
    # a model field directly, unless the name resolves to a selected output.
    if call.outer is None:
        outputs = set(call.dimensions) | set(call.measures)
        outputs.update(ref.alias for ref in call.projection_refs)
        used.extend(name for name in _names(call.sort) if name not in outputs)
    unshared = [name for name in dict.fromkeys(used)
                if name.casefold() in known and name.casefold() not in shared]
    if not unshared or not shared:
        return None
    quoted = lambda names: ", ".join(json.dumps(name) for name in names)  # noqa: E731
    return _FEEDBACK["unshared"].format(
        groups=quoted(str(groups[index].get("name")) for index in lines),
        unshared=quoted(unshared),
        shared=quoted(sorted(shared.values(), key=str.casefold)),
    )
