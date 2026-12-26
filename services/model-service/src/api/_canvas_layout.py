"""Apply a canvas layout change set to the stored canvas layout.

The Model Builder canvas sends only the entries it changed, not its whole
layout, so a layout save never replaces what another write stored since the
canvas loaded (a version revert, another tab). ``tables`` and ``edges`` change
entry by entry: an entry is replaced whole, or removed when its value is
``null``. Any other top-level key (``notes``, ``layoutOptions``, ...) is
replaced whole, or removed when its value is ``null``. Everything the change
set does not name is kept as stored. The draft-revision check
(``shared.db.model_draft_revision``) still refuses a save made from a stale
view of the model.
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status

ENTRY_MAPS = ("tables", "edges")


def apply_canvas_layout_changes(
    stored: dict[str, Any] | None, changes: dict[str, Any],
) -> dict[str, Any]:
    """Return a new layout: ``stored`` with ``changes`` applied."""
    layout = dict(stored or {})
    for key, value in changes.items():
        if key in ENTRY_MAPS:
            if not isinstance(value, dict) or any(
                entry is not None and not isinstance(entry, dict)
                for entry in value.values()
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"canvas_layout_changes.{key} must map each id to its "
                        "whole layout entry, or to null to remove it."
                    ),
                )
            current = layout.get(key)
            entries = dict(current) if isinstance(current, dict) else {}
            for entry_id, entry in value.items():
                if entry is None:
                    entries.pop(entry_id, None)
                else:
                    entries[entry_id] = entry
            layout[key] = entries
        elif value is None:
            layout.pop(key, None)
        else:
            layout[key] = value
    return layout
