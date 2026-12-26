"""Messages shown to modellers for aggregate build and refresh outcomes."""
from __future__ import annotations

import json
from pathlib import Path

_COPY = json.loads(
    Path(__file__).with_suffix(".json").read_text(encoding="utf-8")
)
BUILD_MESSAGES: dict[str, str] = _COPY["messages"]
_LEGACY_PREFIXES: dict[str, str] = _COPY["legacy_prefixes"]


def display_aggregate_build_message(message: str | None) -> str | None:
    """Translate previously stored build diagnostics for display."""
    if message:
        wrapped = message.startswith(_COPY["legacy_materialisation_prefix"])
        for prefix, key in _LEGACY_PREFIXES.items():
            if message.startswith(prefix) or (wrapped and f": {prefix}" in message):
                return BUILD_MESSAGES[key]
    return message


def display_advisor_diagnostic(entry: object) -> object:
    """Format run history without changing the stored diagnostic."""
    if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
        return entry
    message = entry["message"]
    if entry.get("step") == "context":
        message = message.partition(_COPY["legacy_context_version_suffix"])[0]
    elif entry.get("step") == "materialise":
        message = display_aggregate_build_message(message)
    else:
        return entry
    return {**entry, "message": message}
