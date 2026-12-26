"""In-place edits of a QueryToolCall's dimension list and sort.

Shared by the pre-validation repairs in ``planning/validation.py`` and the
model-first dimension substitution in ``planning/model_first.py``. Every
helper keeps ``call.dimensions`` and ``call.dimension_refs`` aligned.
"""
from __future__ import annotations

from typing import Any

from src.tools.expressions import DimRef
from src.tools.spec import QueryToolCall


def replace_dimension_ref(
    call: QueryToolCall,
    old_alias: str,
    replacement: DimRef,
) -> None:
    refs = list(call.dimension_refs or [])
    replaced = False
    new_refs: list[DimRef] = []
    for ref in refs:
        if ref.alias == old_alias:
            new_refs.append(replacement)
            replaced = True
        else:
            new_refs.append(ref)
    if not replaced:
        new_refs = [
            replacement if dimension == old_alias else ref
            for dimension, ref in zip(call.dimensions, refs, strict=False)
        ]
    call.dimension_refs = new_refs
    call.dimensions = [ref.alias for ref in new_refs]


def replace_dimension_ref_with_many(
    call: QueryToolCall,
    old_alias: str,
    replacements: list[DimRef],
) -> None:
    """Replace one ref by several, keeping the first occurrence of an alias."""
    refs = list(call.dimension_refs or [])
    new_refs: list[DimRef] = []
    replaced = False
    existing_aliases: set[str] = set()
    for ref in refs:
        if ref.alias == old_alias:
            for replacement in replacements:
                if replacement.alias not in existing_aliases:
                    new_refs.append(replacement)
                    existing_aliases.add(replacement.alias)
            replaced = True
        elif ref.alias not in existing_aliases:
            new_refs.append(ref)
            existing_aliases.add(ref.alias)
    if not replaced:
        new_refs = refs
    call.dimension_refs = new_refs
    call.dimensions = [ref.alias for ref in new_refs]


def rename_sort_dimension(
    call: QueryToolCall,
    old_alias: str,
    new_alias: str,
) -> None:
    if old_alias == new_alias:
        return
    for item in call.sort:
        if isinstance(item, dict) and item.get("name") == old_alias:
            item["name"] = new_alias


def replace_sort_with_temporal_parts(
    call: QueryToolCall,
    old_alias: str,
    year_alias: str,
    part_alias: str,
) -> None:
    """A sort on the replaced period key becomes year then part, without
    duplicating a year key the plan already sorts by."""
    replaced = False
    new_sort: list[dict[str, Any]] = []
    already_sorted = {
        item.get("name") for item in call.sort if isinstance(item, dict)
    }
    for item in call.sort:
        if isinstance(item, dict) and item.get("name") == old_alias:
            direction = item.get("direction", "asc")
            if year_alias not in already_sorted:
                new_sort.append({"name": year_alias, "direction": direction})
            new_sort.append({"name": part_alias, "direction": direction})
            replaced = True
        else:
            new_sort.append(item)
    if replaced and new_sort != call.sort:
        call.sort = new_sort
