"""Public error diagnoses shared by producers, delivery and prompt history.

Persisted answers and exception details are untrusted diagnostics. Only typed
fault metadata selects fixed messages; old or unknown categories fail closed.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.guardrails.refuse import render_refusal


_MESSAGES = json.loads(Path(__file__).with_name("public_errors.json").read_text(encoding="utf-8"))
_MESSAGES["no_llm_config"] = render_refusal("no_llm_config").message


def public_error_message(reason: str, error_type: str | None = None) -> str:
    message = _MESSAGES.get(reason, _MESSAGES["internal_error"])
    if isinstance(message, dict):
        return message.get(error_type, message["default"])
    return message


def public_plan(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """Keep the query and refusal reason without exposing private turn diagnostics."""
    if not isinstance(plan, dict):
        return None
    private = {"original_answer_blocked", "detail", "raw", "traceback", "stack_trace"}
    return {key: value for key, value in plan.items() if key not in private}


def safe_persisted_error_answer(turn: Any) -> str:
    """Render typed fault metadata without reading saved answers or details."""
    messages: set[str] = set()
    for action in (getattr(turn, "guardrail_actions", None) or []):
        if not isinstance(action, dict):
            continue
        reason = action.get("reason")
        if not isinstance(reason, str) or reason not in _MESSAGES:
            continue
        error_type = action.get("error_type")
        messages.add(public_error_message(
            reason, error_type if isinstance(error_type, str) else None,
        ))
    if len(messages) == 1:
        return next(iter(messages))
    if messages:
        return public_error_message("query_service_error")
    return public_error_message("internal_error")
