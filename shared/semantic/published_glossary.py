"""Published glossary terms and descriptions over a governed target surface."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Set
from typing import Any

Target = tuple[str, str]
_FIELD_TYPES = {"dimension", "measure", "column"}


def published_entries(
    entries: Iterable[dict[str, Any]],
    available: Set[Target] | None,
) -> Iterator[dict[str, Any]]:
    """Apply entry publication and require a bind verdict for every attachment.

    An absent verdict is reserved for building an authoring snapshot.
    Consumption callers must pass the available targets from the field surface.
    """
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        attachments = entry.get("attachments")
        if attachments is not None and not isinstance(attachments, list):
            continue
        if (
            entry.get("status") == "approved"
            and entry.get("superseded_by") is None
            and entry.get("visibility") in ("show", None)
            and (available is None or all(
                isinstance(attachment, dict) and (
                    (attachment.get("target_type") == "concept" and not attachment.get("target_id"))
                    or (
                        attachment.get("target_type") in _FIELD_TYPES
                        and (attachment["target_type"], str(attachment.get("target_id"))) in available
                    )
                )
                for attachment in attachments or ()
            ))
        ):
            yield entry


def published_translations(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Readers never see an AI draft that no person has accepted."""
    return [row for row in rows if row.get("source") != "llm"]


def glossary_descriptions(
    snapshot: dict[str, Any], available: Set[Target] | None,
) -> dict[str, dict[str, str]]:
    """Select glossary overrides by field ID, preferring direct attachments."""
    entries = published_entries(snapshot.get("glossary_entries") or (), available)
    best: dict[tuple[str, str], tuple[int, str]] = {}
    for entry in entries:
        version = entry.get("version") or 0
        definition = entry.get("definition") or ""
        for att in entry.get("attachments") or ():
            if not isinstance(att, dict):
                continue
            target_type = att.get("target_type")
            target_id = str(att.get("target_id") or "")
            if not target_type or not target_id:
                continue
            key = (target_type, target_id)
            prev = best.get(key)
            if prev is None or version > prev[0]:
                best[key] = (version, definition)

    descriptions: dict[str, dict[str, str]] = {"dimensions": {}, "measures": {}}
    for kind in ("dimension", "measure"):
        for field in snapshot.get(f"{kind}s") or ():
            field_id = str(field.get("id") or "")
            if available is not None and (kind, field_id) not in available:
                continue
            entry = best.get((kind, field_id))
            if entry is None:
                entry = best.get(("column", str(field.get("source_column_id") or "")))
            if entry and entry[1]:
                descriptions[f"{kind}s"][field_id] = entry[1]
    return descriptions
