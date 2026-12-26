"""Governed value display and date range extraction for narration."""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from shared.semantic.kpi_formatter import format_measure_value


def format_number(
    value: Any,
    fmt: str | None,
    currency_symbol: str = "",
    currency_code: str = "",
) -> str:
    if value is None:
        return ""
    return format_measure_value(value, fmt, currency=currency_code, currency_symbol=currency_symbol)


def format_rows(
    rows: list[dict[str, Any]],
    columns: list[str],
    measure_formats: dict[str, str | None],
    currency_symbol: str = "$",
    currency_code: str = "",
) -> list[dict[str, str]]:
    """Return a copy of rows with numeric measure values pre-formatted.

    Non-measure columns and non-numeric values pass through as strings.
    """
    formatted: list[dict[str, str]] = []
    for row in rows:
        new_row: dict[str, str] = {}
        for col in columns:
            val = row.get(col)
            new_row[col] = format_number(
                val, measure_formats.get(col),
                currency_symbol=currency_symbol, currency_code=currency_code,
            )
        formatted.append(new_row)
    return formatted


def prepare_narration_evidence(
    rows: list[dict[str, Any]],
    columns: list[str],
    measure_formats: dict[str, str | None] | None,
    *,
    fixtures: dict[str, Any] | None = None,
    shape_facts: dict[str, Any] | None = None,
    currency_symbol: str = "",
    currency_code: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    """Give both narrators the same display values while retaining raw judge evidence."""
    if not measure_formats:
        return rows, fixtures, shape_facts

    def display(value: Any, column: str | None) -> Any:
        fmt = measure_formats.get(column) if column is not None else None
        return format_number(value, fmt, currency_symbol, currency_code) if fmt and value is not None else value

    def row_display(row: dict[str, Any]) -> dict[str, Any]:
        return {column: display(value, column) for column, value in row.items()}

    def fields_display(record: dict[str, Any], column: str | None, *keys: str) -> dict[str, Any]:
        return {**record, **{key: display(record[key], column) for key in keys if key in record}}

    def extrema_display(
        stats: dict[str, Any], column: str, min_key: str, max_key: str,
    ) -> dict[str, Any]:
        entry = fields_display(stats, column, min_key, max_key)
        for row_key in ("min_row", "max_row"):
            if (row := stats.get(row_key)) is not None:
                entry[row_key] = row_display(row)
        return entry

    def series_display(series: dict[str, Any], column: str | None) -> dict[str, Any]:
        return {
            label: fields_display(stats, column, "min_value", "max_value")
            for label, stats in series.items()
        }

    def ranking_display(ranking: dict[str, Any]) -> dict[str, Any]:
        shown = fields_display(ranking, ranking.get("sort_metric"), "boundary_value")
        for key in ("top_boundary", "bottom_boundary"):
            if isinstance(ranking.get(key), dict):
                shown[key] = row_display(ranking[key])
        return shown

    def fixture_display(key: str, value: Any) -> Any:
        if key in ("first_row", "last_row") and value is not None:
            return row_display(value)
        if key == "measures":
            return {
                column: extrema_display(stats, column, "minimum", "maximum")
                for column, stats in value.items()
            }
        if key == "series" and value and (column := value.get("value_field")):
            return {
                **value, "by_series": series_display(value["by_series"], column),
            }
        if key == "ranking" and value:
            return ranking_display(value)
        if key == "observed_range" and value:
            return {
                column: fields_display(bounds, column, "first", "last")
                for column, bounds in value.items()
            }
        if key == "filter_window" and value:
            return fields_display(value, value.get("field"), "start", "end")
        return value

    def fact_display(key: str, value: Any, value_column: str | None) -> Any:
        if key == "value":
            return display(value, value_column)
        if key == "extrema" and value:
            return {
                column: extrema_display(stats, column, "min", "max")
                for column, stats in value.items()
            }
        if key == "series_coverage" and value:
            return series_display(value, value_column)
        if key == "ranking" and value:
            return ranking_display(value)
        if key == "breakdown" and value:
            return {
                **value,
                **{
                    name: fields_display(value[name], value_column, "value")
                    for name in ("smallest_category", "largest_category") if name in value
                },
            }
        if key == "composition" and value:
            return fields_display(value, value_column, "largest_part")
        return value

    if fixtures:
        fixtures = {key: fixture_display(key, value) for key, value in fixtures.items()}
    if shape_facts and isinstance(raw_facts := shape_facts.get("narration_facts"), dict):
        value_column = raw_facts.get("value_label")
        facts = {key: fact_display(key, value, value_column) for key, value in raw_facts.items()}
        shape_facts = {**shape_facts, "narration_facts": facts}

    formatted_rows = format_rows(rows, columns, measure_formats, currency_symbol, currency_code)
    return formatted_rows, fixtures, shape_facts


def _is_date_value(v: Any) -> bool:
    if isinstance(v, (date, datetime)):
        return True
    if isinstance(v, str) and len(v) >= 8:
        try:
            datetime.fromisoformat(v.replace("Z", "+00:00"))
            return True
        except (ValueError, TypeError):
            return False
    return False


_QUARTER_RE = re.compile(
    r"^(\d{4})[- ]?Q([1-4])$|^Q([1-4])[- ]?(\d{4})$", re.IGNORECASE,
)

_MONTH_NAMES = {
    m.lower(): i
    for i, m in enumerate(
        [
            "january", "february", "march", "april", "may", "june",
            "july", "august", "september", "october", "november", "december",
        ],
        1,
    )
}
_MONTH_ABBR = {m[:3]: i for m, i in _MONTH_NAMES.items()}


def _parse_sortable(v: Any) -> tuple | None:
    """Parse a value into a sortable tuple for date-range ordering.

    Returns (year, sub_period) tuples for comparable ordering, or None
    if the value cannot be parsed as a temporal value.
    """
    if isinstance(v, datetime):
        return (v.year, v.month, v.day, v.hour, v.minute, v.second)
    if isinstance(v, date):
        return (v.year, v.month, v.day)
    if isinstance(v, (int, float)) and 1900 <= v <= 2200:
        return (int(v), 0, 0)

    s = str(v).strip()
    if not s:
        return None

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    except (ValueError, TypeError):
        pass

    m = _QUARTER_RE.match(s)
    if m:
        year = int(m.group(1) or m.group(4))
        qtr = int(m.group(2) or m.group(3))
        return (year, qtr * 3, 0)

    parts = re.split(r"[\s,/-]+", s)
    if len(parts) == 2:
        month_str, year_str = None, None
        for p in parts:
            low = p.lower().rstrip(".")
            if low in _MONTH_NAMES:
                month_str = _MONTH_NAMES[low]
            elif low in _MONTH_ABBR:
                month_str = _MONTH_ABBR[low]
            elif p.isdigit() and 1900 <= int(p) <= 2200:
                year_str = int(p)
            elif p.isdigit() and 1 <= int(p) <= 12:
                month_str = int(p)
        if month_str and year_str:
            return (year_str, month_str, 0)

    return None


def _part_order(text: str) -> tuple:
    """Order for a time part without a year: month 9 comes before month 12."""
    month = text.strip().lower()
    month = _MONTH_NAMES.get(month) or _MONTH_ABBR.get(month)
    if month:
        return (0, month, text)
    try:
        return (0, float(text), text)
    except ValueError:
        return (1, 0, text)


def extract_date_ranges(
    rows: list[dict[str, Any]],
    columns: list[str],
    temporal_columns: set[str] | frozenset[str] | None = None,
    measure_columns: set[str] | frozenset[str] | None = None,
) -> dict[str, tuple[str, str]]:
    """Return {column: (min_str, max_str)} for the result's time columns.

    Bug-10646: a column's name never makes it a date. A column is a candidate
    when the plan/model declares it temporal (``temporal_columns``: metadata
    or typed-expression field roles), or when its values are typed dates
    (date/datetime objects or ISO date strings). A measure
    (``measure_columns``) is never a candidate. Sorts by parsed temporal value
    rather than string representation to handle month names and quarter labels.
    """
    declared = set(temporal_columns or ())
    measures = set(measure_columns or ())
    candidates: list[str] = []
    for col in columns:
        if col in measures:
            continue
        if col in declared:
            candidates.append(col)
            continue
        if rows:
            first_val = rows[0].get(col)
            if _is_date_value(first_val):
                candidates.append(col)

    result: dict[str, tuple[str, str]] = {}
    for col in candidates:
        raw_vals = [r.get(col) for r in rows if r.get(col) is not None]
        if len(raw_vals) < 2:
            continue
        parsed = []
        for v in raw_vals:
            key = _parse_sortable(v)
            if key is not None:
                parsed.append((key, str(v)))
        if len(parsed) < 2:
            sorted_strs = sorted(set(str(v) for v in raw_vals), key=_part_order)
            if sorted_strs[0] != sorted_strs[-1]:
                result[col] = (sorted_strs[0], sorted_strs[-1])
            continue
        parsed.sort(key=lambda t: t[0])
        unique = list(dict.fromkeys(p[1] for p in parsed))
        if len(unique) >= 2:
            result[col] = (parsed[0][1], parsed[-1][1])
    return result
