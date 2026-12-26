"""Reusable data-quality checks for analytical shape decisions."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from shared.result_members import ResultMembers, column_members

from src.charts.coordinates import pie_weights, restore_declared_decimals
from src.planning.contracts import DataQualityFinding, FieldRole, ShapeContract, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole

# Each fault ``pie_weights`` can name, with the finding that blocks the pie for it.
_PIE_WEIGHT_FINDINGS = (
    ("unavailable", "pie_unavailable_values", "A part-of-whole chart requires a value for each member."),
    ("negative", "pie_negative_values", "Pie charts require non-negative values."),
    ("zero_total", "pie_zero_total", "Pie charts require a non-zero total."),
    ("nonfinite_total", "pie_nonfinite_total", "The values add up to more than a chart can draw."),
)


def _dict_rows(columns: list[str], rows: list[dict[str, Any]] | list[list[Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    first = rows[0]
    if isinstance(first, dict):
        return [row for row in rows if isinstance(row, dict)]
    out: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, list):
            out.append({col: row[idx] if idx < len(row) else None for idx, col in enumerate(columns)})
    return out


def _value_columns(contract: ShapeContract, columns: list[str]) -> list[str]:
    bound = contract.renderer_binding
    candidates = [
        bound.get("value"),
        bound.get("y"),
        bound.get("x") if bound.get("y") is None else None,
    ]
    return [c for c in candidates if c in columns]


def _axis_column(contract: ShapeContract, columns: list[str]) -> str | None:
    for key in ("x", "segment", "category", "temporal"):
        col = contract.renderer_binding.get(key)
        if col in columns:
            return col
    return columns[0] if columns else None


def _series_column(contract: ShapeContract, columns: list[str]) -> str | None:
    col = contract.renderer_binding.get("series")
    return col if col in columns else None


def _month_index(value: Any) -> int | None:
    """Month ordinal for YYYY-MM only (not daily dates)."""
    if value is None:
        return None
    text = str(value)
    match = re.match(r"^(\d{4})-(\d{2})$", text)
    if not match:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return year * 12 + month


def _day_ordinal(value: Any) -> int | None:
    """Calendar day ordinal for YYYY-MM-DD (and timestamps truncated to date).

    Bug-10145 / FC-03: use real ``date.toordinal()`` so month boundaries do not
    invent fictitious missing days (the previous year*372+month*31+day formula
    padded every month to 31 days).
    """
    if value is None:
        return None
    text = str(value).strip()
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if not match:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    day = int(match.group(3))
    try:
        from datetime import date
        return date(year, month, day).toordinal()
    except ValueError:
        return None


def _timestamp_sort_key(value: Any) -> tuple[int, Any] | None:
    """Full timestamp key when a value carries time-of-day (Bug-10145 / FC-03)."""
    if value is None:
        return None
    text = str(value).strip()
    match = re.match(
        r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?",
        text,
    )
    if not match:
        return None
    try:
        from datetime import datetime
        second = int(match.group(6) or 0)
        dt = datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
            int(match.group(5)),
            second,
        )
        return (0, dt.timestamp())
    except ValueError:
        return None


def _bound_value_roles(
    contract: ShapeContract,
    roles: list[FieldRole] | None,
    columns: list[str],
) -> list[FieldRole]:
    if not roles:
        return []
    by_name = {role.name: role for role in roles}
    bound: list[FieldRole] = []
    for col in _value_columns(contract, columns):
        role = by_name.get(col)
        if role is not None and isinstance(role.role, ValueRole):
            bound.append(role)
    if bound:
        return bound
    return [
        role for role in roles
        if isinstance(role.role, ValueRole) and role.role != ValueRole.NONE
    ]


def _non_additive_value_roles(roles: list[FieldRole]) -> list[FieldRole]:
    return [role for role in roles if role.is_additive is not True]


def complete_series(
    plan: Any, roles: list[FieldRole], ranking_boundary: dict[str, Any] | None,
    truncated: bool, rows_available: int | None, row_count: int,
) -> bool:
    """Only an unrestricted series supports claims about absent periods."""
    if truncated or ranking_boundary is not None or rows_available not in (None, row_count):
        return False
    restrictions = ("limit_explicit", "where", "where_refs", "having", "having_refs", "result_filter")
    if any(getattr(plan, key, None) for key in restrictions):
        return False
    temporal = {role.name for role in roles if role.role == AxisRole.TEMPORAL}
    return all(
        isinstance(item, dict) and (item.get("name") or item.get("field")) in temporal
        for item in getattr(plan, "sort", None) or []
    )


def evaluate_shape_data_quality(
    *,
    contract: ShapeContract,
    columns: list[str],
    rows: list[dict[str, Any]] | list[list[Any]],
    limits: ShapeLimits,
    roles: list[FieldRole] | None = None,
    chart_members: ResultMembers | None = None,
    decimal_columns: list[str] | None = None,
    check_period_gaps: bool = True,
) -> list[DataQualityFinding]:
    """``decimal_columns`` names the router's exact decimals sent as text."""
    dict_rows = _dict_rows(columns, rows)
    findings: list[DataQualityFinding] = []

    if not dict_rows:
        findings.append(DataQualityFinding(
            code="empty_result",
            severity="info",
            message="The query returned no rows.",
            affected_columns=[],
        ))
        return findings

    if len(dict_rows) > limits.max_chart_rows:
        findings.append(DataQualityFinding(
            code="too_many_chart_rows",
            severity="block_chart",
            message="The result row count exceeds the configured chart row limit.",
            affected_columns=columns,
        ))

    def member_keys(column: str, *, include_nulls: bool = True) -> list[str]:
        values = [row.get(column) for row in dict_rows]
        return [
            key for (key, _), value in zip(column_members(column, values, chart_members), values)
            if include_nulls or value is not None
        ]

    x_binding = contract.renderer_binding.get("x")
    if x_binding == "period" and "period" not in columns:
        findings.append(DataQualityFinding(
            code="missing_period_key",
            severity="block_chart",
            message="The year and calendar-part columns could not be combined into one period axis.",
            affected_columns=[c for c in columns],
        ))

    value_roles = _bound_value_roles(contract, roles, columns)
    non_additive = _non_additive_value_roles(value_roles)
    composition_like = (
        contract.shape == AnalyticalShape.STACKED_COMPOSITION
        or contract.chart_preference in {"pie", "stacked_bar"}
        or "pie_suitable" in contract.data_quality_checks
        or "additive_values" in contract.data_quality_checks
    )
    if composition_like and non_additive:
        findings.append(DataQualityFinding(
            code="non_additive_composition",
            severity="block_chart",
            message="Part-of-whole charts require positively additive measures.",
            affected_columns=[role.name for role in non_additive],
        ))

    if contract.shape == AnalyticalShape.STACKED_COMPOSITION:
        if (
            "additive_values" not in contract.data_quality_checks
            and "pie_suitable" not in contract.data_quality_checks
            and not roles
        ):
            findings.append(DataQualityFinding(
                code="stacked_requires_additive_values",
                severity="block_chart",
                message="Stacked composition requires additive part-of-whole values.",
                affected_columns=_value_columns(contract, columns),
            ))

    if "additive_values" in contract.data_quality_checks and roles is not None:
        if non_additive:
            findings.append(DataQualityFinding(
                code="additive_values_failed",
                severity="block_chart",
                message="Declared additive_values check failed: measure is not additive.",
                affected_columns=[role.name for role in non_additive],
            ))
        elif not value_roles:
            findings.append(DataQualityFinding(
                code="additive_values_failed",
                severity="block_chart",
                message="Declared additive_values check failed: no additive value roles found.",
                affected_columns=_value_columns(contract, columns),
            ))

    if "category_limit" in contract.data_quality_checks:
        axis_col = _axis_column(contract, columns)
        if axis_col:
            category_count = len(set(member_keys(axis_col)))
            if category_count > limits.max_bar_categories:
                findings.append(DataQualityFinding(
                    code="too_many_bar_categories",
                    severity="block_chart",
                    message="The category count exceeds the configured bar chart limit.",
                    affected_columns=[axis_col],
                ))

    if "pie_suitable" in contract.data_quality_checks:
        axis_col = _axis_column(contract, columns)
        value_cols = _value_columns(contract, columns)
        value_col = value_cols[0] if value_cols else None
        if axis_col and axis_col in columns and AxisRole.TEMPORAL in contract.required_axes:
            findings.append(DataQualityFinding(
                code="pie_temporal_axis",
                severity="block_chart",
                message="Pie charts cannot truthfully represent temporal axes.",
                affected_columns=[axis_col],
            ))
        # Bug-13442: one segment fills the whole circle and reads as 100 percent,
        # whatever share of the population it really is.
        segment_count = len(set(member_keys(axis_col))) if axis_col else 0
        if axis_col and segment_count < 2:
            findings.append(DataQualityFinding(
                code="pie_single_segment",
                severity="block_chart",
                message="A part-of-whole chart needs at least two segments.",
                affected_columns=[axis_col],
            ))
        if axis_col and segment_count > limits.max_pie_segments:
            findings.append(DataQualityFinding(
                code="pie_too_many_segments",
                severity="block_chart",
                message="The category count exceeds the configured pie segment limit.",
                affected_columns=[axis_col],
            ))
        if value_col:
            # The renderer's own pie rule decides, so a pie is offered only when it can be drawn.
            faults = pie_weights(
                value for value, in restore_declared_decimals(
                    [value_col], [[row.get(value_col)] for row in dict_rows], decimal_columns,
                )
            ).faults
            for fault, code, message in _PIE_WEIGHT_FINDINGS:
                if fault in faults:
                    findings.append(DataQualityFinding(
                        code=code,
                        severity="block_chart",
                        message=message,
                        affected_columns=[value_col],
                    ))

    if "time_series" in contract.data_quality_checks:
        temporal_col = contract.renderer_binding.get("x") or contract.renderer_binding.get("temporal")
        if temporal_col in columns:
            null_count = sum(1 for row in dict_rows if row.get(temporal_col) is None)
            if null_count:
                findings.append(DataQualityFinding(
                    code="null_temporal_keys",
                    severity="block_chart",
                    message="Time-series charts require non-null temporal keys.",
                    affected_columns=[temporal_col],
                ))
            counts = Counter(member_keys(temporal_col, include_nulls=False))
            duplicates = [key for key, count in counts.items() if count > 1]
            if duplicates and contract.shape == AnalyticalShape.TIME_SERIES:
                findings.append(DataQualityFinding(
                    code="duplicate_temporal_keys",
                    severity="block_chart",
                    message="Single-series time charts require one row per temporal key.",
                    affected_columns=[temporal_col],
                ))
            month_indexes = sorted({
                idx for idx in (_month_index(row.get(temporal_col)) for row in dict_rows)
                if idx is not None
            })
            if check_period_gaps and len(month_indexes) >= 2:
                expected = month_indexes[-1] - month_indexes[0] + 1
                if expected > len(month_indexes):
                    findings.append(DataQualityFinding(
                        code="missing_monthly_periods",
                        severity="warning",
                        message="The monthly series has missing periods.",
                        affected_columns=[temporal_col],
                    ))

    if "multi_series" in contract.data_quality_checks:
        series_col = _series_column(contract, columns)
        temporal_col = contract.renderer_binding.get("x") or contract.renderer_binding.get("temporal")
        if series_col:
            series_keys = member_keys(series_col)
            series_values = set(series_keys)
            if len(series_values) > limits.max_line_series:
                findings.append(DataQualityFinding(
                    code="too_many_line_series",
                    severity="block_chart",
                    message="The number of series exceeds the configured multi-line limit.",
                    affected_columns=[series_col],
                ))
            if temporal_col:
                coverage: dict[str, set[str]] = defaultdict(set)
                for series_key, temporal_key in zip(series_keys, member_keys(temporal_col)):
                    coverage[series_key].add(temporal_key)
                sizes = {len(v) for v in coverage.values()}
                if len(sizes) > 1:
                    findings.append(DataQualityFinding(
                        code="uneven_series_coverage",
                        severity="warning",
                        message="Series cover different numbers of temporal periods.",
                        affected_columns=[series_col, temporal_col],
                    ))

    for value_col in _value_columns(contract, columns):
        nulls = sum(1 for row in dict_rows if row.get(value_col) is None)
        if nulls:
            findings.append(DataQualityFinding(
                code="null_measure_values",
                severity="warning",
                message="Some value cells are null and should be described carefully.",
                affected_columns=[value_col],
            ))

    if "matrix_size" in contract.data_quality_checks:
        if len(dict_rows) > limits.max_bar_categories * limits.max_grouped_measures:
            findings.append(DataQualityFinding(
                code="large_matrix_table",
                severity="warning",
                message="The matrix-shaped result is large and should stay table-first.",
                affected_columns=columns,
            ))

    if "table_size" in contract.data_quality_checks:
        if len(dict_rows) > limits.max_bar_categories:
            findings.append(DataQualityFinding(
                code="large_table_result",
                severity="warning",
                message="The table result exceeds the compact chart category limit.",
                affected_columns=columns,
            ))

    return findings
