"""Versioned metadata for agent result sets.

The contract is intentionally independent of the semantic-query trace.  It is
persisted with the turn and exposed to every client even when query visibility
is disabled, because completeness is a property of the answer, not debug data.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol
from uuid import uuid4

from shared.security.execute_contract import answer_narrowed_by_row_security
from shared.semantic.kpi_formatter import measure_spreadsheet_override, supports_measure_format


RESULT_META_VERSION = 1


class ExecutionResult(Protocol):
    rows_returned: int
    applied_limit: int
    truncated: bool
    has_more: bool


def execution_result_meta(
    execution: ExecutionResult,
    *,
    limit_explicit: bool,
) -> dict[str, Any]:
    """Describe one query result without confusing an intentional top-N with truncation."""
    rows = int(execution.rows_returned)
    boundary = getattr(execution, "ranking_boundary", None) or {}
    tie_cap_reached = boundary.get("tie_cap_reached") is True
    partial = bool(execution.truncated) or tie_cap_reached
    result = {
        "version": RESULT_META_VERSION,
        "result_id": str(uuid4()),
        "completeness": "partial" if partial else "complete",
        "overflow": partial,
        "reasons": ["ranking_tie_cap" if tie_cap_reached else "query_row_limit"] if partial else [],
        "rows_returned": rows,
        "effective_row_limit": int(execution.applied_limit),
        "limit_source": "user_requested" if limit_explicit else "system_default",
        "user_requested_limit": int(execution.applied_limit) if limit_explicit else None,
        "total_rows": None if partial else rows,
        # A full tie fetch proves uncertainty, not an additional peer. There
        # may be exactly this many rows in the source.
        "total_rows_lower_bound": rows + 1 if partial and not tie_cap_reached else rows,
        "narrowed_by_row_security": answer_narrowed_by_row_security(execution),
    }
    for field in ("route_reason", "cache_status", "cached_parts"):
        evidence = getattr(execution, field, None)
        if evidence:
            result[field] = evidence
    if scope := getattr(execution, "drill_scope", None):
        result["drill_scope"] = scope
    decimal_columns = getattr(execution, "decimal_columns", None)
    if decimal_columns is not None:
        result["decimal_columns"] = decimal_columns
    measure_formats = getattr(execution, "measure_formats", {})
    if rows > 0 and (
        measure_formats is None or any(not supports_measure_format(fmt) for fmt in measure_formats.values())
    ):
        result["number_formats_unavailable"] = True
    column_types = getattr(execution, "column_types", None)
    if column_types:
        result["column_types"] = column_types
    column_roles = getattr(execution, "column_roles", None)
    if column_roles:
        result["column_roles"] = column_roles
    return result


def measure_format_annotation(columns: Iterable[str], measure_formats: dict[str, str | None]) -> dict[str, Any]:
    """The answer's measure formats, in the fields of a query result's annotation.

    A null format means the measure's declared format does not hold for this answer.
    """
    measures: dict[str, dict[str, Any]] = {}
    for column in columns:
        if column not in measure_formats:
            continue
        token = measure_formats[column]
        measures[column] = {"format": token}
        if token and (code := measure_spreadsheet_override(token)) is not None:
            measures[column]["worksheet_format"] = code
    return {"measures": measures}


def derived_result_meta(
    executions: Iterable[ExecutionResult],
    *,
    rows_returned: int,
) -> dict[str, Any]:
    """Describe a recipe/compound result after every contributing step is checked."""
    steps = list(executions)
    partial_steps = [
        index for index, item in enumerate(steps)
        if item.truncated or (getattr(item, "ranking_boundary", None) or {}).get("tie_cap_reached") is True
    ]
    partial = bool(partial_steps)
    reasons = ["input_row_limit"] if partial else []
    if any((getattr(item, "ranking_boundary", None) or {}).get("tie_cap_reached") is True
           for item in steps):
        reasons.append("ranking_tie_cap")
    return {
        "version": RESULT_META_VERSION,
        "result_id": str(uuid4()),
        "completeness": "partial" if partial else "complete",
        "overflow": partial,
        "reasons": reasons,
        "rows_returned": int(rows_returned),
        "effective_row_limit": None,
        "limit_source": "derived",
        "user_requested_limit": None,
        "total_rows": int(rows_returned) if not partial else None,
        "total_rows_lower_bound": int(rows_returned),
        "partial_step_indexes": partial_steps,
    }


def unknown_result_meta(*, rows_returned: int | None = None) -> dict[str, Any]:
    """Represent a historical result whose completeness was never recorded."""
    return {
        "version": RESULT_META_VERSION,
        "result_id": None,
        "completeness": "unknown",
        "overflow": None,
        "reasons": ["legacy_turn_without_completeness_metadata"],
        "rows_returned": rows_returned,
        "effective_row_limit": None,
        "limit_source": "unknown",
        "user_requested_limit": None,
        "total_rows": None,
        "total_rows_lower_bound": None,
    }
