"""P5.1 — published execute-response identity shared by ordinary clients.

Authority: ``work/tessallite-2-0-migration-plan.md`` P5.1.

Every supported client that returns an analytical execute answer must expose
the same published identity fields from query-router ``ExecuteResponse``:
ordered ``columns``, ``rows``, durable ``receipt_id`` when present, and
honest ``truncated`` / ``row_limit`` flags. Clients may format for their
transport, but must not drop these fields silently.
"""
from __future__ import annotations

from typing import Any, Mapping


REQUIRED_EXECUTE_IDENTITY_FIELDS = (
    "columns",
    "rows",
    "receipt_id",
    "truncated",
    "row_limit",
)


def extract_execute_identity(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pull the published execute-identity subset from a router/client payload."""
    raw = payload or {}
    columns = raw.get("columns")
    if not isinstance(columns, list):
        columns = []
    rows = raw.get("rows")
    if not isinstance(rows, (list, tuple)):
        rows = []
    receipt = raw.get("receipt_id")
    if receipt is not None:
        receipt = str(receipt).strip() or None
    truncated = bool(raw.get("truncated"))
    row_limit = raw.get("row_limit")
    if row_limit is not None:
        try:
            row_limit = int(row_limit)
        except (TypeError, ValueError):
            row_limit = None
    return {
        "columns": [str(c) for c in columns],
        "rows": list(rows),
        "receipt_id": receipt,
        "truncated": truncated,
        "row_limit": row_limit,
    }


def missing_execute_identity_fields(payload: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return required identity keys absent from *payload* (key missing entirely)."""
    raw = payload or {}
    return tuple(name for name in REQUIRED_EXECUTE_IDENTITY_FIELDS if name not in raw)


def format_execute_identity_footer(identity: Mapping[str, Any]) -> str:
    """Human-readable footer for text transports (MCP tool output)."""
    lines: list[str] = []
    receipt = identity.get("receipt_id")
    if receipt:
        lines.append(f"receipt_id: {receipt}")
    if identity.get("truncated"):
        cap = identity.get("row_limit")
        cap_txt = f" (row_limit={cap})" if cap is not None else ""
        lines.append(f"truncated: true{cap_txt}")
    return "\n".join(lines)


__all__ = [
    "REQUIRED_EXECUTE_IDENTITY_FIELDS",
    "extract_execute_identity",
    "format_execute_identity_footer",
    "missing_execute_identity_fields",
]
