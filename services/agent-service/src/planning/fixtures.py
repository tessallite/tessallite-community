"""Deterministic result fixtures (C2). Built from rows, plan, metadata, config."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from shared.result_members import ResultMembers, column_members, member_label_overrides

from src.planning.contracts import FieldRole
from src.planning.enums import AxisRole, ValueRole
from src.planning.quality import _day_ordinal, _month_index, complete_series
from src.planning.result_rules import to_decimal
from src.planning.temporal import temporal_filter_range

_MONTH_NAME_ORDER = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


@dataclass
class ResultFixtures:
    row_count: int
    truncated: bool | None = None
    rows_available: int | None = None
    limit_from_plan: int | None = None
    rows_sent_to_narrator: int | None = None
    column_roles: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    measures: dict[str, dict[str, Any]] = field(default_factory=dict)
    sort: dict[str, Any] | None = None
    first_row: dict[str, Any] | None = None
    last_row: dict[str, Any] | None = None
    observed_range: dict[str, Any] | None = None
    filter_window: dict[str, Any] | None = None
    missing_periods: list[dict[str, Any]] | None = None
    series: dict[str, Any] | None = None
    safeguard_findings: list[dict[str, Any]] = field(default_factory=list)
    eligible_shapes: list[dict[str, Any]] = field(default_factory=list)
    chart_setting: str | None = None
    ranking: dict[str, Any] | None = None

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "output_row_count": self.row_count,
            # Retained for existing trace/result-rule consumers; same output scope.
            "row_count": self.row_count,
            "truncated": self.truncated,
            # Bug-10269: the statistics below cover the returned rows only.
            "row_scope": (
                "bounded_ranking_ties" if (self.ranking or {}).get("tie_cap_reached") is True
                else "first_rows_of_larger_result" if self.truncated else None
            ),
            "rows_available": self.rows_available,
            "limit_from_plan": self.limit_from_plan,
            "rows_sent_to_narrator": self.rows_sent_to_narrator,
            "column_roles": list(self.column_roles),
            "counts": dict(self.counts),
            "measures": dict(self.measures),
            "sort": self.sort,
            "first_row": self.first_row,
            "last_row": self.last_row,
            "observed_range": self.observed_range,
            "filter_window": self.filter_window,
            "missing_periods": self.missing_periods,
            "series": self.series,
            "safeguard_findings": list(self.safeguard_findings),
            "eligible_shapes": list(self.eligible_shapes),
            "chart_setting": self.chart_setting,
            "ranking": self.ranking,
        }
        return {key: value for key, value in payload.items() if value is not None}


def build_result_fixtures(
    *,
    rows: list[dict[str, Any]],
    roles: list[FieldRole],
    plan: Any = None,
    truncated: bool = False,
    rows_available: int | None = None,
    rows_sent_to_narrator: int | None = None,
    chart_setting: str | None = None,
    measure_formats: dict[str, str | None] | None = None,
    ranking_boundary: dict[str, Any] | None = None,
    chart_members: ResultMembers | None = None,
) -> ResultFixtures:
    """Compute fixtures from canonical executed rows. Never from the question."""
    counts = {
        "axes": sum(1 for role in roles if isinstance(role.role, AxisRole)),
        "temporal": sum(1 for role in roles if role.role == AxisRole.TEMPORAL),
        "categories": sum(
            1
            for role in roles
            if role.role in {AxisRole.CATEGORY, AxisRole.SERIES, AxisRole.ORDINAL}
        ),
        "values": sum(
            1
            for role in roles
            if isinstance(role.role, ValueRole) and role.role != ValueRole.NONE
        ),
    }
    sort = _sort_from_plan(plan)
    limit = _limit_from_plan(plan)
    member_labels = member_label_overrides(rows, chart_members or {})
    labelled_rows = [{**row, **label} for row, label in zip(rows, member_labels)] if member_labels else rows
    measures = _measure_stats(labelled_rows, roles, measure_formats)
    temporal_names = [role.name for role in roles if role.role == AxisRole.TEMPORAL]
    category_names = [
        role.name
        for role in roles
        if role.role in {AxisRole.CATEGORY, AxisRole.SERIES, AxisRole.ORDINAL}
    ]
    value_names = [
        role.name
        for role in roles
        if isinstance(role.role, ValueRole) and role.role != ValueRole.NONE
    ]
    observed = _observed_range(rows, temporal_names)
    filter_window = _filter_window_from_plan(plan, roles)
    missing_periods = _missing_periods(rows, temporal_names) if complete_series(
        plan, roles, ranking_boundary, truncated, rows_available, len(rows),
    ) else []
    series = _series_coverage(rows, temporal_names, category_names, value_names, chart_members)
    findings = _result_level_findings(
        rows=rows,
        measures=measures,
        missing_periods=missing_periods,
        series=series,
        temporal_names=temporal_names,
        category_names=category_names,
        value_names=value_names,
    )
    return ResultFixtures(
        row_count=len(rows),
        truncated=bool(truncated),
        rows_available=rows_available if rows_available is not None else len(rows),
        limit_from_plan=limit,
        rows_sent_to_narrator=rows_sent_to_narrator,
        column_roles=[role.as_trace() for role in roles],
        counts=counts,
        measures=measures,
        sort=sort,
        first_row=dict(labelled_rows[0]) if rows else None,
        last_row=dict(labelled_rows[-1]) if rows else None,
        observed_range=observed,
        filter_window=filter_window,
        missing_periods=missing_periods or None,
        series=series,
        safeguard_findings=findings,
        chart_setting=chart_setting,
        ranking=dict(ranking_boundary) if ranking_boundary is not None else None,
    )


def _sort_from_plan(plan: Any) -> dict[str, Any] | None:
    sort = getattr(plan, "sort", None) if plan is not None else None
    if not isinstance(sort, list) or not sort:
        return None
    first = sort[0]
    if not isinstance(first, dict):
        return None
    name = first.get("name") or first.get("field")
    direction = first.get("dir") or first.get("direction")
    if not name:
        return None
    return {"field": name, "direction": direction}


def _limit_from_plan(plan: Any) -> int | None:
    if plan is None:
        return None
    if not bool(getattr(plan, "limit_explicit", False)):
        return None
    limit = getattr(plan, "limit", None)
    return limit if isinstance(limit, int) else None


def _filter_window_from_plan(plan: Any, roles: list[FieldRole]) -> dict[str, Any] | None:
    """Describe a single applicable source window in the executed filters."""
    where = getattr(plan, "where", None) if plan is not None else None
    if not isinstance(where, list):
        return None
    temporal_fields = {
        role.temporal_source or role.name for role in roles if role.role == AxisRole.TEMPORAL
    }
    if not temporal_fields:
        temporal_fields = {
            item["name"] for item in where
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
    windows = [
        {"field": name, "start": bounds[0], "end": bounds[1]}
        for name in temporal_fields if (bounds := temporal_filter_range(name, where, plan)) is not None
    ]
    return windows[0] if len(windows) == 1 else None


def _measure_stats(
    rows: list[dict[str, Any]],
    roles: list[FieldRole],
    measure_formats: dict[str, str | None] | None = None,
) -> dict[str, dict[str, Any]]:
    formats = measure_formats or {}
    stats: dict[str, dict[str, Any]] = {}
    for role in roles:
        if not isinstance(role.role, ValueRole) or role.role == ValueRole.NONE:
            continue
        cells = [row.get(role.name) for row in rows]
        parsed: list[tuple[int, Decimal]] = []
        nulls = 0
        non_numeric = 0
        for index, cell in enumerate(cells):
            if cell is None:
                nulls += 1
                continue
            number = to_decimal(cell)
            if number is None or not number.is_finite():
                # Round-3 P2: date/text scalars are not nulls.
                non_numeric += 1
                continue
            parsed.append((index, number))
        entry: dict[str, Any] = {
            "null_count": nulls,
            "non_null_count": len(parsed) + non_numeric,
            "numeric_count": len(parsed),
            "non_numeric_count": non_numeric,
            "all_non_negative": bool(parsed) and all(value >= 0 for _, value in parsed),
        }
        fmt = formats.get(role.name)
        if fmt:
            entry["display_format"] = fmt
        if parsed:
            low_index, _ = min(parsed, key=lambda item: item[1])
            high_index, _ = max(parsed, key=lambda item: item[1])
            entry["minimum"] = cells[low_index]
            entry["maximum"] = cells[high_index]
            entry["min_row"] = dict(rows[low_index])
            entry["max_row"] = dict(rows[high_index])
        stats[role.name] = entry
    return stats


def _temporal_sort_key(value: Any) -> tuple[int, Any]:
    # Bug-10145 / FC-03: same-day timestamps must order by time-of-day, not
    # collapse to a shared date ordinal (which retained input order).
    from src.planning.quality import _timestamp_sort_key

    ts = _timestamp_sort_key(value)
    if ts is not None:
        return ts
    # Round-3 P1-C: prefer full-day order so YYYY-MM-DD values are not collapsed
    # to a shared month key (which made observed_range depend on input order).
    day = _day_ordinal(value)
    if day is not None:
        return (1, day)
    month = _month_index(value)
    if month is not None:
        return (2, month)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (3, value)
    text = str(value).strip().lower()
    if text in _MONTH_NAME_ORDER:
        return (4, _MONTH_NAME_ORDER[text])
    return (5, text)


def _observed_range(rows: list[dict[str, Any]], temporal_names: list[str]) -> dict[str, Any] | None:
    if not rows or not temporal_names:
        return None
    out: dict[str, Any] = {}
    for name in temporal_names:
        values = [row.get(name) for row in rows if row.get(name) is not None]
        if not values:
            continue
        ordered = sorted(values, key=_temporal_sort_key)
        out[name] = {"first": ordered[0], "last": ordered[-1]}
    return out or None


def _missing_periods(
    rows: list[dict[str, Any]],
    temporal_names: list[str],
) -> list[dict[str, Any]]:
    if not rows or not temporal_names:
        return []
    findings: list[dict[str, Any]] = []
    for name in temporal_names:
        raw_values = [row.get(name) for row in rows if row.get(name) is not None]
        # Daily axes must not be diagnosed with monthly-continuity logic.
        if any(_day_ordinal(v) is not None for v in raw_values):
            day_indexes = sorted({
                idx for idx in (_day_ordinal(v) for v in raw_values) if idx is not None
            })
            if len(day_indexes) < 2:
                continue
            # Bug-10145 / FC-03: DATE_TRUNC(week) labels are also YYYY-MM-DD.
            # When observed spacing is weekly-or-coarser, withhold the daily
            # continuity claim rather than inventing six missing days per week.
            spacings = [
                right - left
                for left, right in zip(day_indexes, day_indexes[1:])
                if right > left
            ]
            if spacings and min(spacings) >= 7:
                continue
            expected = day_indexes[-1] - day_indexes[0] + 1
            if expected <= len(day_indexes):
                continue
            # Report gaps without inventing calendar labels for every ordinal.
            findings.append({
                "field": name,
                "code": "missing_daily_periods",
                "missing_count": expected - len(day_indexes),
                "observed_count": len(day_indexes),
                "expected_count": expected,
            })
            continue
        indexes = sorted({
            idx for idx in (_month_index(v) for v in raw_values) if idx is not None
        })
        if len(indexes) < 2:
            continue
        expected = indexes[-1] - indexes[0] + 1
        if expected <= len(indexes):
            continue
        missing = []
        present = set(indexes)
        for idx in range(indexes[0], indexes[-1] + 1):
            if idx not in present:
                year, month = divmod(idx, 12)
                if month == 0:
                    year -= 1
                    month = 12
                missing.append(f"{year:04d}-{month:02d}")
        findings.append({
            "field": name,
            "code": "missing_monthly_periods",
            "missing": missing,
            "observed_count": len(indexes),
            "expected_count": expected,
        })
    return findings


def _series_coverage(
    rows: list[dict[str, Any]],
    temporal_names: list[str],
    category_names: list[str],
    value_names: list[str],
    chart_members: ResultMembers | None = None,
) -> dict[str, Any] | None:
    if not rows or not temporal_names or not category_names:
        return None
    series_col = category_names[0]
    temporal_col = temporal_names[0]
    value_col = value_names[0] if value_names else None
    coverage: dict[str, dict[str, Any]] = {}
    periods_by_series: dict[str, dict[str, Any]] = defaultdict(dict)
    values_by_series: dict[str, list[tuple[Decimal, Any]]] = defaultdict(list)
    members = column_members(series_col, [row.get(series_col) for row in rows], chart_members)
    periods = column_members(temporal_col, [row.get(temporal_col) for row in rows], chart_members)
    for row, (key, _), (period_key, _) in zip(rows, members, periods):
        bucket = coverage.setdefault(key, {"row_count": 0})
        bucket["row_count"] += 1
        period = row.get(temporal_col)
        if period is not None:
            periods_by_series[key].setdefault(period_key, period)
        if value_col is not None:
            cell = row.get(value_col)
            if (number := to_decimal(cell)) is not None and number.is_finite():
                values_by_series[key].append((number, cell))
    for key, values in values_by_series.items():
        bucket = coverage[key]
        bucket["min_value"] = min(values, key=lambda item: item[0])[1]
        bucket["max_value"] = max(values, key=lambda item: item[0])[1]
    for key, series_periods in periods_by_series.items():
        ordered = sorted(series_periods.values(), key=_temporal_sort_key)
        bucket = coverage[key]
        bucket["first_period"] = ordered[0]
        bucket["last_period"] = ordered[-1]
        bucket["period_count"] = len(ordered)
    sizes = {len(v) for v in periods_by_series.values()}
    return {
        "series_field": series_col,
        "temporal_field": temporal_col,
        "value_field": value_col,
        "by_series": {label: coverage[key] for key, label in dict(members).items()},
        "even_coverage": len(sizes) <= 1,
    }


def _result_level_findings(
    *,
    rows: list[dict[str, Any]],
    measures: dict[str, dict[str, Any]],
    missing_periods: list[dict[str, Any]],
    series: dict[str, Any] | None,
    temporal_names: list[str],
    category_names: list[str],
    value_names: list[str],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for item in missing_periods:
        grain = "daily" if item["code"] == "missing_daily_periods" else "monthly"
        findings.append({
            "code": item["code"],
            "severity": "warning",
            "message": f"The {grain} series on {item['field']} has missing periods.",
            "affected_columns": [item["field"]],
        })
    if series and series.get("even_coverage") is False:
        findings.append({
            "code": "uneven_series_coverage",
            "severity": "warning",
            "message": "Series cover different numbers of temporal periods.",
            "affected_columns": [
                c for c in (series.get("series_field"), series.get("temporal_field")) if c
            ],
        })
    for name, stats in measures.items():
        if stats.get("null_count"):
            findings.append({
                "code": "null_measure_values",
                "severity": "warning",
                "message": "Some value cells are null and should be described carefully.",
                "affected_columns": [name],
            })
    for name in temporal_names:
        nulls = sum(1 for row in rows if row.get(name) is None)
        if nulls:
            findings.append({
                "code": "null_temporal_keys",
                "severity": "warning",
                "message": "Some temporal keys are null.",
                "affected_columns": [name],
            })
    del category_names, value_names  # reserved for future result-level facts
    return findings
