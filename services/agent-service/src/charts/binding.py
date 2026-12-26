"""Project a shaped result into the positional column layout a chart expects.

The renderers (html and echarts) are positional. The registry binding names
which result column plays x, y, series, segment, value, lines, or cards. This
module is the only place that translates one into the other.
"""
from __future__ import annotations

from typing import Any

from src.charts.coordinates import plot_number

# Each tuple is the RENDERER's positional column order, not the binding's key
# order. Both renderers are label-first: the html renderer reads row[0] as the
# axis label and the echarts consumer takes columns[0] as the category axis. A
# horizontal bar puts the measure on x and the category on y, so h_bar is the
# one chart whose positional order is the reverse of its binding key names.
# When a renderer changes, this table must change with it.
_LAYOUT: dict[str, tuple[str, ...]] = {
    "bar": ("x", "y"),
    "h_bar": ("y", "x"),
    "line": ("x", "y"),
    "pie": ("segment", "value"),
    "multi_line": ("x", "series", "y"),
    "multi_line_wide": ("x", "lines"),
    "grouped_bar": ("x", "y"),
    "stacked_bar": ("x", "series", "y"),
}
_MULTI_KEYS = frozenset({"lines", "y", "cards"})


def project_for_chart(
    chart_type: str | None,
    binding: dict[str, str] | None,
    columns: list[str],
    rows: list[list[Any]],
    *,
    dimension_columns: set[str] | None = None,
) -> tuple[list[str], list[list[Any]], str | None]:
    """Return (columns, rows, note). ``note`` is None when the projection was
    applied, otherwise the reason the canonical layout was kept."""
    if not chart_type or chart_type == "kpi" or not binding or not columns:
        return columns, rows, None
    layout = _LAYOUT.get(chart_type)
    if layout is None:
        return columns, rows, None
    ordered: list[str] = []
    for key in layout:
        raw = binding.get(key)
        if raw is None:
            if key == "series" and chart_type == "stacked_bar":
                continue  # wide-form stacked bar: x plus value columns
            return columns, rows, f"binding_unresolved:{key}"
        names = [n.strip() for n in raw.split(",")] if key in _MULTI_KEYS else [raw]
        for name in names:
            if name not in columns:
                return columns, rows, f"binding_column_missing:{name}"
            if name not in ordered:
                ordered.append(name)
    if chart_type in {"grouped_bar", "stacked_bar", "multi_line_wide"}:
        # Value columns not named by the binding keep their relative order after the named ones.
        for name in columns:
            if (
                name not in ordered and name not in (dimension_columns or ())
                and _looks_numeric(rows, columns.index(name))
            ):
                ordered.append(name)
    index = [columns.index(name) for name in ordered]
    projected = [[row[i] if i < len(row) else None for i in index] for row in rows]
    return ordered, projected, None


def _looks_numeric(rows: list[list[Any]], idx: int) -> bool:
    return any(idx < len(row) and plot_number(row[idx]) is not None for row in rows)
