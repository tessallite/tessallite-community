"""Bounded leading narrator control record (C7, C7r, C8)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

CONTROL_RECORD_MAX_BYTES = 512
ANSWER = "answer"
REFUSE = "refuse"
PROMPT_INJECTION = "prompt_injection"


@dataclass(frozen=True)
class NarratorControl:
    action: Literal["answer", "refuse"]
    shape_id: str | None = None
    presentation: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class SplitNarration:
    control: NarratorControl | None
    answer_text: str
    raw: str
    pending: bool = False


def split_narration(raw: str, *, final: bool = True) -> SplitNarration:
    """Separate a bounded leading control object from the answer.

    Streaming and completed responses use the same grammar. A newline inside
    a possible JSON object is not a decision; incomplete prefixes stay pending
    until completed, invalid, or beyond the control-record byte limit.
    """
    text = raw or ""
    lead = text.lstrip()
    if not lead:
        return SplitNarration(
            control=None, answer_text=text, raw=text,
            pending=not final and len(text.encode("utf-8")) <= CONTROL_RECORD_MAX_BYTES,
        )
    if not lead.startswith("{"):
        return SplitNarration(control=None, answer_text=text.lstrip(), raw=text)
    try:
        # A record can contain at most this many characters as well as bytes.
        # The answer after it does not count towards the record's limit.
        payload, end = json.JSONDecoder().raw_decode(lead[:CONTROL_RECORD_MAX_BYTES])
    except json.JSONDecodeError as exc:
        pending = (not final and len(text.encode("utf-8")) <= CONTROL_RECORD_MAX_BYTES
                   and _incomplete_json(lead, exc))
        return SplitNarration(
            control=None, answer_text="" if pending else text.lstrip(), raw=text,
            pending=pending,
        )
    record_end = len(text) - len(lead) + end
    if len(text[:record_end].encode("utf-8")) > CONTROL_RECORD_MAX_BYTES:
        return SplitNarration(control=None, answer_text=text.lstrip(), raw=text)
    control = _parse_payload(payload)
    if control is None:
        return SplitNarration(control=None, answer_text=text.lstrip(), raw=text)
    return SplitNarration(control=control, answer_text=lead[end:].lstrip(), raw=text)


def _incomplete_json(text: str, error: json.JSONDecodeError) -> bool:
    """Whether more tokens could complete this bounded JSON prefix."""
    if error.pos >= len(text) or error.msg.startswith("Unterminated string"):
        return True
    tail = text[error.pos:]
    if error.msg == "Expecting value":
        return tail == "-" or any(value.startswith(tail) for value in (
            "true", "false", "null", "NaN", "Infinity", "-Infinity",
        ))
    if error.msg == "Invalid \\uXXXX escape":
        return re.fullmatch(r"u[0-9a-fA-F]{0,4}", tail) is not None
    if error.msg == "Expecting ',' delimiter":
        # raw_decode reads the integer before an unfinished decimal/exponent.
        return re.fullmatch(r"(?:\.[0-9]*|[eE][+-]?[0-9]*)", tail) is not None
    return False


def _parse_payload(payload: Any) -> NarratorControl | None:
    if not isinstance(payload, dict):
        return None
    action = payload.get("action")
    if action == REFUSE:
        return NarratorControl(action=REFUSE, reason=str(payload.get("reason") or PROMPT_INJECTION))
    if action != ANSWER:
        return None
    shape_id = payload.get("shape_id")
    presentation = payload.get("presentation")
    return NarratorControl(
        action=ANSWER,
        shape_id=str(shape_id) if isinstance(shape_id, str) and shape_id else None,
        presentation=str(presentation) if isinstance(presentation, str) and presentation else None,
    )


def validate_answer_choice(
    control: NarratorControl | None,
    offered: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """Return (shape_id, presentation) when the answer choice is eligible."""
    if control is None or control.action != ANSWER:
        return None
    if not control.shape_id or not control.presentation:
        return None
    for item in offered:
        if item.get("shape_id") != control.shape_id:
            continue
        presentations = item.get("presentations") or []
        if control.presentation in presentations:
            return control.shape_id, control.presentation
    return None
