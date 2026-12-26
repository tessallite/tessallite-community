"""Render a chart as an HTML string using Charts.css semantic tables.

Charts.css styles ordinary <table> elements into charts via CSS classes.
KPI tiles are rendered as plain HTML — no chart framework needed.
"""
from __future__ import annotations

import html
import json
import math
import secrets
from collections.abc import Callable
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from sys import float_info
from typing import Any

from shared.result_members import (
    ResultMembers, column_members, combined_members, member_label_overrides, wire_members,
)
from shared.semantic.kpi_formatter import measure_spreadsheet_override, serialize_kpi_number
from src.charts.coordinates import line_coordinate, pie_weights, plot_number, zero_based_line_bounds
from src.charts.signed_columns import render_signed_columns
from src.narrate.formatting import format_number


_ValueLabel = Callable[[str, Any], str]


_SIZE_MAP = {
    "sm": "max-width:400px;height:200px",
    "md": "max-width:600px;height:300px",
    "lg": "max-width:800px;height:400px",
}

_LINE_SIZE_MAP = {
    "sm": "width:100%;max-width:none;height:220px",
    "md": "width:100%;max-width:none;height:300px",
    "lg": "width:100%;max-width:none;height:400px",
}

# The service image packages the same palette file the chat hosts import.
_service = Path(__file__).resolve().parents[2]
_palette_path = _service / "config" / "chartPalettes.json"
if not _palette_path.is_file():
    _palette_path = _service.parents[1] / "shared-ui" / "src" / "utils" / "chartPalettes.json"
_PALETTES: dict[str, list[str]] = json.loads(_palette_path.read_text(encoding="utf-8"))


def _wrapper_id() -> str:
    return f"tsc-{secrets.token_hex(4)}"


def _palette_style(palette: str, wrapper_id: str) -> str:
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])
    rules = " ".join(f"--color-{i + 1}: {c};" for i, c in enumerate(colors))
    return (
        f"#{wrapper_id} .charts-css {{ --labels-size: 3rem; {rules} }} "
        f"#{wrapper_id} .charts-css th {{ white-space: nowrap; font-size: 12px; line-height: 1.15; }}"
    )


def _esc(value: Any) -> str:
    return html.escape(str(value) if value is not None else "")


def _display_value(value: Any, measure_format: str | None, currency_code: str) -> str:
    """Format a returned number; returned text is shown exactly as returned."""
    if isinstance(value, str):
        return value
    return format_number(value, measure_format, currency_code=currency_code)


def _display_cell(value: Any, measure_format: str | None, currency_code: str) -> str:
    if value is None:
        return "—"
    return _display_value(value, measure_format, currency_code)


def _axis_label(column: str, value: float, value_label: _ValueLabel) -> str:
    return value_label(column, int(value) if value.is_integer() else value)


def _chart_gap(column: str, raw: Any, value_label: _ValueLabel) -> str:
    return f'<td title="{_esc(value_label(column, raw))}" style="visibility:hidden"></td>'


_AMBIGUOUS_PROJECTION_NOTICE = (
    "Chart unavailable because multiple returned rows share the same axis and series values. "
    "Showing the governed result table instead."
)


def _chart_unavailable_notice(message: str) -> str:
    return (
        '<p class="chart-unavailable-notice" '
        'style="margin:8px 0 4px;font-size:12px;color:#4a5a52">'
        f"{_esc(message)}</p>"
    )


def _build_table(
    columns: list[str],
    rows: list[list[Any]],
    measure_formats: dict[str, str | None] | None = None,
    currency_code: str = "",
    *,
    chart_members: ResultMembers | None = None,
) -> str:
    formats = measure_formats or {}
    overrides = _table_member_labels(columns, rows, chart_members)
    header_style = (
        "padding:8px 10px;text-align:left;font-weight:700;"
        "border-bottom:1px solid #b8c8c0;border-right:1px solid #d7e1dc;"
        "background:#f3f7f4;color:#0f1f18;white-space:nowrap"
    )
    cell_base_style = (
        "padding:7px 10px;border-bottom:1px solid #d7e1dc;"
        "border-right:1px solid #e1e8e4;color:#0f1f18;white-space:nowrap"
    )
    cells_header = "".join(f'<th style="{header_style}">{_esc(c)}</th>' for c in columns)
    body_rows = []
    for index, row in enumerate(rows):
        labels = overrides[index] if overrides else {}
        cells = "".join(
            f'<td style="{cell_base_style};text-align:{"right" if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else "left"};'
            'font-variant-numeric:tabular-nums">'
            f'{_esc(labels[col] if col in labels else _display_cell(v, formats.get(col), currency_code))}</td>'
            for col, v in zip(columns, row)
        )
        body_rows.append(f"<tr>{cells}</tr>")
    return (
        '<div class="rendered-data-table" '
        'style="overflow-x:auto;margin-top:12px;border:1px solid #c8d6cf;'
        'border-radius:4px;background:#fff">'
        '<table style="border-collapse:collapse;font-size:12px;width:100%;margin:0">'
        f"<thead><tr>{cells_header}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )


def render_table(
    columns: list[str],
    rows: list[list[Any]],
    *,
    measure_formats: dict[str, str | None] | None = None,
    currency_code: str = "",
    chart_members: ResultMembers | None = None,
) -> str:
    if not columns or not rows:
        return ""
    return _build_table(columns, rows, measure_formats, currency_code, chart_members=chart_members)


def _json_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (Decimal, int, float)):
        finite = value.is_finite() if isinstance(value, Decimal) else (
            not isinstance(value, float) or math.isfinite(value)
        )
        return serialize_kpi_number(value) if finite else None
    return str(value)


def _artifact_rows(
    columns: list[str], rows: list[list[Any]], exact_numeric_columns: set[str] | None = None,
) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        serialized = {}
        for idx, col in enumerate(columns):
            value = row[idx] if idx < len(row) else None
            encoded = _json_value(value)
            if exact_numeric_columns is not None and isinstance(encoded, str) and isinstance(value, (Decimal, int, float)):
                exact_numeric_columns.add(col)
            serialized[col] = encoded
        out.append(serialized)
    return out


def governed_table_display_rows(
    columns: list[str],
    rows: list[list[Any]],
    measure_formats: dict[str, str | None],
    currency_code: str = "",
) -> list[dict[str, str]]:
    """Format table cells while leaving nulls and booleans to the client."""
    return [
        {
            col: _display_value(value, measure_formats.get(col), currency_code)
            for col, value in zip(columns, row)
            if value is not None and not isinstance(value, bool)
        }
        for row in rows
    ]


def _table_member_labels(
    columns: list[str], rows: list[list[Any]], chart_members: ResultMembers | None,
) -> list[dict[str, str]]:
    if not chart_members:
        return []
    return member_label_overrides(
        [dict(zip(columns, row)) for row in rows], chart_members, for_table=True,
    )


def governed_table(
    columns: list[str],
    rows: list[list[Any]],
    measure_formats: dict[str, str | None] | None,
    currency_code: str = "",
    *,
    chart_members: ResultMembers | None = None,
) -> dict[str, Any]:
    exact_numeric_columns: set[str] = set()
    table = {
        "table_columns": list(columns),
        "table_rows": _artifact_rows(columns, rows, exact_numeric_columns),
    }
    if labels := _table_member_labels(columns, rows, chart_members):
        table["table_member_labels"] = labels
    if exact_numeric_columns:
        table["decimal_columns"] = sorted(exact_numeric_columns)
    if measure_formats is not None:
        table["table_display_rows"] = governed_table_display_rows(
            columns, rows, measure_formats, currency_code,
        )
    return table


def render_visual_artifact(
    chart_type: str | None,
    columns: list[str],
    rows: list[list[Any]],
    palette: str = "default",
    size: str = "md",
    include_table: bool = True,
    legacy_html: str | None = None,
    binding: dict[str, str] | None = None,
    table_columns: list[str] | None = None,
    table_rows: list[list[Any]] | None = None,
    measure_formats: dict[str, str | None] | None = None,
    currency_code: str = "",
    *,
    chart_members: ResultMembers | None = None,
) -> str:
    if not columns or not rows:
        return ""
    exact_numeric_columns: set[str] = set()
    payload = {
        "kind": "tessallite.visual.v1",
        "renderer": "echarts",
        "chart_type": chart_type,
        "columns": list(columns),
        "rows": _artifact_rows(columns, rows, exact_numeric_columns),
        "palette": palette,
        "size": size,
        "include_table": include_table,
        "binding": dict(binding or {}),
    }
    if chart_type and chart_type != "kpi":
        member_columns = columns[:1]
        if len(columns) >= 3 and (
            chart_type == "multi_line"
            or chart_type == "stacked_bar" and (not binding or binding.get("series") == columns[1])
        ):
            member_columns = columns[:2]
        extra_member_columns = [
            column for column, entries in (chart_members or {}).items()
            if column not in member_columns and len(entries) == len(rows)
        ] if len(member_columns) == 2 else []
        payload["chart_members"] = {
            **{
                column: (chart_members or {}).get(column)
                or wire_members([(row[index] if index < len(row) else None,) for row in rows])
                for index, column in enumerate(member_columns)
            },
            **{column: chart_members[column] for column in extra_member_columns},
        }
        if measure_formats:
            chart_formats = {column: measure_formats.get(column) for column in columns if column in measure_formats}
            payload["measure_formats"] = chart_formats
            if overrides := {
                column: code for column, token in chart_formats.items()
                if token and (code := measure_spreadsheet_override(token)) is not None
            }:
                payload["worksheet_formats"] = overrides
            if currency_code:
                payload["currency_code"] = currency_code
    # Bug-10146 / FC-04: keep the canonical table separate from the chart
    # projection so selecting one measure for a chart cannot strip other
    # requested columns from the accompanying data table.
    if table_columns and table_rows is not None:
        payload.update(governed_table(
            table_columns, table_rows, measure_formats, currency_code, chart_members=chart_members,
        ))
    else:
        if labels := _table_member_labels(columns, rows, chart_members):
            payload["table_member_labels"] = labels
        if measure_formats is not None:
            payload["table_display_rows"] = governed_table_display_rows(columns, rows, measure_formats, currency_code)
    if exact_numeric_columns:
        payload["decimal_columns"] = sorted(exact_numeric_columns.union(payload.get("decimal_columns", [])))
    if legacy_html:
        payload["legacy_html"] = legacy_html
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _render_kpi(formatted: str) -> str:
    return (
        '<div style="text-align:center;padding:24px 0">'
        f'<span style="font-size:2.5rem;font-weight:700">{_esc(formatted)}</span>'
        "</div>"
    )


def _render_multi_kpi(columns: list[str], row: list[Any], value_label: _ValueLabel) -> str:
    tiles = []
    for i, col in enumerate(columns):
        val = row[i] if i < len(row) else None
        formatted = value_label(col, val)
        label = col.replace("_", " ").title()
        tiles.append(
            '<div style="flex:1;text-align:center;padding:16px 8px;'
            'min-width:140px">'
            f'<div style="font-size:12px;font-weight:600;color:#666;'
            f'margin-bottom:4px">{_esc(label)}</div>'
            f'<div style="font-size:1.8rem;font-weight:700">'
            f'{_esc(formatted)}</div>'
            '</div>'
        )
    return (
        '<div style="display:flex;flex-wrap:wrap;justify-content:center;'
        'gap:8px;padding:16px 0">'
        + "".join(tiles)
        + '</div>'
    )


def _max_measure(rows: list[list[Any]], col_idx: int = 1) -> float:
    vals = [abs(n) for r in rows
            if len(r) > col_idx and (n := plot_number(r[col_idx])) is not None]
    return max(vals, default=1) or 1


# F-023-20 — bar/column bars are sized by magnitude (Charts.css cannot draw
# below the baseline), so a negative value would otherwise be visually
# identical to a positive one of the same size. Negative cells get a
# distinct fill colour and the displayed number keeps its sign, so a loss
# month in a profit chart is unmistakable at a glance.
_NEGATIVE_BAR_COLOR = "#B33A3A"


def _negative_cell_style(val: float | None) -> str:
    """Return an inline ``--color`` override for negative measure cells."""
    if val is not None and val < 0:
        return f"; --color: {_NEGATIVE_BAR_COLOR}"
    return ""


def _chart_title(text: str) -> str:
    if not text:
        return ""
    return (
        f'<div style="font-size:13px;font-weight:600;margin-bottom:4px;'
        f'color:#444">{_esc(text)}</div>'
    )


def _legend_html(labels: list[str], palette: str) -> str:
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])
    parts = []
    for i, label in enumerate(labels):
        c = colors[i % len(colors)]
        parts.append(
            f'<span style="display:inline-block;width:12px;height:12px;'
            f'background:{c};margin-right:4px"></span>{_esc(label)}&nbsp;&nbsp;'
        )
    return f'<div style="font-size:12px;margin-bottom:4px">{" ".join(parts)}</div>'


def _axis_labels_html(labels: list[Any]) -> str:
    if not labels:
        return ""
    cells = "".join(
        '<span style="overflow:hidden;text-overflow:clip;white-space:nowrap">'
        f"{_esc(label)}</span>"
        for label in labels
    )
    return (
        '<div class="ts-axis-labels" '
        f'style="display:grid;grid-template-columns:repeat({len(labels)},minmax(0,1fr));'
        'gap:4px;margin-top:8px;font-size:11px;font-weight:600;color:#111;'
        'line-height:1.1;text-align:center">'
        f"{cells}</div>"
    )


def _line_chart_style(wrapper_id: str, bounds: tuple[float, float]) -> str:
    zero = line_coordinate(0.0, bounds) * 100
    return (
        f"#{wrapper_id}.ts-line-chart .charts-css th {{ color: transparent; }} "
        f"#{wrapper_id} .charts-css tbody::after {{ content: ''; position: absolute; "
        f"pointer-events: none; inset-inline: 0; bottom: clamp(0px, {zero}%, calc(100% - 1px)); "
        "border-top: 1px solid var(--primary-axis-color); }"
    )


def _svg_polyline(points: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.2f},{y:.2f}" for x, y in points)


def _nice_axis_bounds(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 1.0
    min_val = min(values)
    max_val = max(values)
    if min_val == max_val:
        if min_val == 0:
            return 0.0, 1.0
        pad = abs(min_val) * 0.1
        if pad == 0:
            return zero_based_line_bounds(values)
    else:
        # Scale the endpoints before subtraction to keep the padding finite.
        pad = max_val * 0.08 - min_val * 0.08
    low = max(-float_info.max, min_val - pad)
    high = min(float_info.max, max_val + pad)
    if min_val >= 0:
        low = 0.0
    if max_val <= 0:
        high = 0.0
    return low, high


def _render_multi_metric_line_svg(
    columns: list[str],
    rows: list[list[Any]],
    measure_indices: list[int],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    labels = [row[0] if row else "" for row in rows]
    series_names = [columns[i] for i in measure_indices]
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])

    width = 900
    height = {"sm": 260, "md": 340, "lg": 430}.get(size, 340)
    left = 64
    right = 64
    top = 32
    bottom = 70
    plot_w = width - left - right
    plot_h = height - top - bottom

    def x_at(idx: int) -> float:
        if len(rows) <= 1:
            return left + plot_w / 2
        return left + (plot_w * idx / (len(rows) - 1))

    paths: list[str] = []
    point_nodes: list[str] = []
    scale_notes: list[str] = []
    axis_groups: list[str] = []
    for si, col_idx in enumerate(measure_indices):
        series = series_names[si]
        raw_values = [row[col_idx] if len(row) > col_idx else None for row in rows]
        values = [plot_number(raw) for raw in raw_values]
        bounds = _nice_axis_bounds([value for value in values if value is not None])
        axis_min, axis_max = bounds
        color = colors[si % len(colors)]
        points = [
            (x_at(i), top + (1 - line_coordinate(v, bounds)) * plot_h) if v is not None else None
            for i, v in enumerate(values)
        ]
        title = _esc(series)
        min_label = _axis_label(series, axis_min, value_label)
        max_label = _axis_label(series, axis_max, value_label)
        for present, segment in groupby(points, key=lambda point: point is not None):
            if not present:
                continue
            path_points = _svg_polyline([point for point in segment if point is not None])
            paths.append(
                f'<polyline data-series="{title}" data-axis-min="{_esc(min_label)}" '
                f'data-axis-max="{_esc(max_label)}" '
                f'points="{path_points}" fill="none" stroke="{color}" '
                'stroke-width="3" stroke-linejoin="round" stroke-linecap="round">'
                f'<title>{title} axis {_esc(min_label)} to {_esc(max_label)}</title>'
                '</polyline>'
            )
        for point, raw, label in zip(points, raw_values, labels):
            if point is None:
                continue
            x, y = point
            display = _esc(value_label(series, raw))
            point_nodes.append(
                f'<circle data-series="{title}" data-label="{_esc(label)}" '
                f'data-value="{display}" '
                f'cx="{x:.2f}" cy="{y:.2f}" r="3.25" fill="{color}">'
                f'<title>{title}: {display}</title>'
                '</circle>'
            )
        scale_notes.append(f"{series} {min_label}-{max_label}")
        if axis_min <= 0 <= axis_max:
            y_zero = top + (1 - line_coordinate(0.0, bounds)) * plot_h
            axis_groups.append(
                f'<line data-zero-series="{title}" x1="{left}" y1="{y_zero:.2f}" '
                f'x2="{width - right}" y2="{y_zero:.2f}" stroke="{color}" '
                'stroke-dasharray="4 3" />'
            )
        if si < 2:
            axis_x = left if si == 0 else width - right
            text_anchor = "end" if si == 0 else "start"
            label_dx = -8 if si == 0 else 8
            tick_x2 = axis_x - 5 if si == 0 else axis_x + 5
            axis_groups.append(
                f'<line x1="{axis_x}" y1="{top}" x2="{axis_x}" y2="{top + plot_h}" '
                f'stroke="{color}" stroke-width="1.5" />'
            )
            axis_groups.append(
                f'<text x="{axis_x + label_dx}" y="{top - 8}" text-anchor="{text_anchor}" '
                f'font-size="11" font-weight="700" fill="#1f2933">{title}</text>'
            )
            for tick in range(5):
                ratio = tick / 4
                tick_value = axis_max * (1 - ratio) + axis_min * ratio
                y = top + (plot_h * ratio)
                axis_groups.append(
                    f'<line x1="{axis_x}" y1="{y:.2f}" x2="{tick_x2}" y2="{y:.2f}" '
                    f'stroke="{color}" stroke-width="1" />'
                )
                axis_groups.append(
                    f'<text x="{axis_x + label_dx}" y="{y + 4:.2f}" text-anchor="{text_anchor}" '
                    f'font-size="10" fill="#1f2933">{_esc(_axis_label(series, tick_value, value_label))}</text>'
                )

    grid = []
    for tick in range(5):
        y = top + (plot_h * tick / 4)
        grid.append(
            f'<line x1="{left}" y1="{y:.2f}" x2="{width - right}" y2="{y:.2f}" '
            'stroke="#d9e2dc" stroke-width="1" />'
        )

    x_labels = []
    for i, label in enumerate(labels):
        x = x_at(i)
        x_labels.append(
            f'<text x="{x:.2f}" y="{height - 24}" text-anchor="middle" '
            'font-size="11" font-weight="600" fill="#111">'
            f'{_esc(label)}</text>'
        )

    legend_items = []
    for si, name in enumerate(series_names):
        color = colors[si % len(colors)]
        x = left + (si * 210)
        legend_items.append(
            f'<g transform="translate({x},14)">'
            f'<rect width="12" height="12" fill="{color}" />'
            f'<text x="18" y="10" font-size="12" fill="#111">{_esc(name)}</text>'
            '</g>'
        )

    scale_text = "Dual-axis scale: " + "; ".join(scale_notes)
    return (
        '<div class="multi-metric-line-chart" data-renderer="multi_metric_line" '
        'style="width:100%;max-width:none;margin-bottom:8px">'
        f'{_chart_title(", ".join(series_names))}'
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{_esc(", ".join(series_names))} by {_esc(columns[0])}" '
        'style="display:block;width:100%;height:auto;min-height:260px;'
        'background:#f7fbf8;border:1px solid #c8d6cf;border-radius:4px">'
        f'<desc>{_esc(scale_text)}</desc>'
        f'{"".join(legend_items)}'
        f'{"".join(grid)}'
        f'{"".join(axis_groups)}'
        f'<line x1="{left}" y1="{top + plot_h}" x2="{width - right}" y2="{top + plot_h}" '
        'stroke="#111" stroke-width="1" />'
        f'{"".join(paths)}{"".join(point_nodes)}{"".join(x_labels)}'
        f'<text x="{left}" y="{height - 6}" font-size="10" fill="#555">{_esc(scale_text)}</text>'
        '</svg></div>'
    )


# ---------------------------------------------------------------------------
# Bar charts
# ---------------------------------------------------------------------------

def _render_column(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    max_val = _max_measure(rows)
    wid = _wrapper_id()
    size_css = _SIZE_MAP.get(size, _SIZE_MAP["md"])
    title = columns[1] if len(columns) > 1 else ""
    body = []
    for row in rows:
        label = _esc(row[0])
        raw = row[1] if len(row) > 1 else None
        val = plot_number(raw)
        if val is None:
            body.append(f'<tr><th scope="row">{label}</th>{_chart_gap(title, raw, value_label)}</tr>')
            continue
        norm = round(abs(val) / max_val, 4)
        neg = _negative_cell_style(val)
        body.append(
            f'<tr><th scope="row">{label}</th>'
            f'<td style="--size: {norm}{neg}"><span class="data">{_esc(value_label(title, raw))}</span></td></tr>'
        )
    return (
        f'<div id="{wid}" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)}</style>'
        f'{_chart_title(title)}'
        f'<table class="charts-css column show-labels show-data-on-hover'
        f' data-spacing-5 show-primary-axis show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table></div>"
    )


def _render_bar(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    max_val = _max_measure(rows)
    wid = _wrapper_id()
    size_css = _SIZE_MAP.get(size, _SIZE_MAP["md"])
    title = columns[1] if len(columns) > 1 else ""
    body = []
    for row in rows:
        label = _esc(row[0])
        raw = row[1] if len(row) > 1 else None
        val = plot_number(raw)
        if val is None:
            body.append(f'<tr><th scope="row">{label}</th>{_chart_gap(title, raw, value_label)}</tr>')
            continue
        norm = round(abs(val) / max_val, 4)
        neg = _negative_cell_style(val)
        body.append(
            f'<tr><th scope="row">{label}</th>'
            f'<td style="--size: {norm}{neg}"><span class="data">{_esc(value_label(title, raw))}</span></td></tr>'
        )
    return (
        f'<div id="{wid}" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)}</style>'
        f'{_chart_title(title)}'
        f'<table class="charts-css bar show-labels show-data-on-hover'
        f' data-spacing-5 show-primary-axis show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table></div>"
    )


# ---------------------------------------------------------------------------
# Line charts
# ---------------------------------------------------------------------------

def _render_line(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    bounds = zero_based_line_bounds(
        value for row in rows if len(row) > 1 and (value := plot_number(row[1])) is not None
    )
    wid = _wrapper_id()
    size_css = f'{_LINE_SIZE_MAP.get(size, _LINE_SIZE_MAP["md"])};margin-bottom:56px'
    title = columns[1] if len(columns) > 1 else ""
    body = []
    prev_norm = None
    for row in rows:
        label = _esc(row[0])
        raw = row[1] if len(row) > 1 else None
        val = plot_number(raw)
        if val is None:
            body.append(f'<tr><th scope="row">{label}</th>{_chart_gap(title, raw, value_label)}</tr>')
            prev_norm = None
            continue
        norm = line_coordinate(val, bounds)
        start = prev_norm if prev_norm is not None else norm
        body.append(
            f'<tr><th scope="row">{label}</th>'
            f'<td style="--start: {start}; --end: {norm}">'
            f'<span class="data">{_esc(value_label(title, raw))}</span></td></tr>'
        )
        prev_norm = norm
    axis = _axis_labels_html([row[0] if row else "" for row in rows])
    return (
        f'<div id="{wid}" class="ts-line-chart" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)} {_line_chart_style(wid, bounds)}</style>'
        f'{_chart_title(title)}'
        f'<table class="charts-css line show-labels show-data-on-hover'
        f' show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table>{axis}</div>"
    )


def _render_multi_line(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
    chart_members: ResultMembers | None = None,
) -> str:
    pivoted = _long_form_pivot(columns, rows, chart_members)
    if pivoted is None:
        return ""
    dates, series_names, pivot = pivoted
    if not dates or not series_names:
        return ""

    bounds = zero_based_line_bounds(
        value for day in pivot.values() for raw in day.values()
        if (value := plot_number(raw)) is not None
    )

    wid = _wrapper_id()
    size_css = f'{_LINE_SIZE_MAP.get(size, _LINE_SIZE_MAP["md"])};margin-bottom:56px'
    prev_norms: dict[str, float | None] = {s: None for s in series_names}
    body = []
    title = columns[2] if len(columns) > 2 else ""

    for date_key, date_label in dates.items():
        cells = f'<th scope="row">{_esc(date_label)}</th>'
        for s in series_names:
            raw = pivot[date_key].get(s)
            val = plot_number(raw)
            if val is None:
                cells += _chart_gap(title, raw, value_label)
                prev_norms[s] = None
                continue
            norm = line_coordinate(val, bounds)
            start = prev_norms[s] if prev_norms[s] is not None else norm
            cells += (
                f'<td style="--start: {start}; --end: {norm}">'
                f'<span class="data">{_esc(value_label(title, raw))}</span></td>'
            )
            prev_norms[s] = norm
        body.append(f"<tr>{cells}</tr>")

    legend = _legend_html(list(series_names.values()), palette)
    axis = _axis_labels_html(list(dates.values()))
    return (
        f'<div id="{wid}" class="ts-line-chart" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)} {_line_chart_style(wid, bounds)}</style>'
        f'{_chart_title(title)}'
        f'{legend}'
        f'<table class="charts-css line multiple show-labels show-data-on-hover'
        f' show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table>{axis}</div>"
    )


def _available_measure_indices(columns: list[str], rows: list[list[Any]]) -> list[int]:
    return [
        index for index in range(1, len(columns))
        if any(len(row) > index and plot_number(row[index]) is not None for row in rows)
    ]


def _render_multi_line_wide(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    """Multi-series line from wide-format data: [dim, measure1, measure2, …]."""
    measure_indices = _available_measure_indices(columns, rows)
    if not measure_indices:
        return ""

    series_names = [columns[i] for i in measure_indices]
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])

    if _measure_scales_are_incompatible(rows, measure_indices):
        return _render_multi_metric_line_svg(columns, rows, measure_indices, palette, size, value_label)
    bounds = zero_based_line_bounds(
        value for row in rows for i in measure_indices
        if len(row) > i and (value := plot_number(row[i])) is not None
    )

    wid = _wrapper_id()
    size_css = f'{_LINE_SIZE_MAP.get(size, _LINE_SIZE_MAP["md"])};margin-bottom:56px'
    prev_norms: dict[int, float | None] = {i: None for i in measure_indices}
    body = []

    for row in rows:
        label = _esc(row[0])
        cells = f'<th scope="row">{label}</th>'
        for ci, col_idx in enumerate(measure_indices):
            raw = row[col_idx] if len(row) > col_idx else None
            val = plot_number(raw)
            if val is None:
                cells += _chart_gap(columns[col_idx], raw, value_label)
                prev_norms[col_idx] = None
                continue
            norm = line_coordinate(val, bounds)
            start = prev_norms[col_idx] if prev_norms[col_idx] is not None else norm
            cells += (
                f'<td style="--start: {start}; --end: {norm}; '
                f'--color: {colors[ci % len(colors)]}">'
                f'<span class="data">{_esc(value_label(columns[col_idx], raw))}</span></td>'
            )
            prev_norms[col_idx] = norm
        body.append(f"<tr>{cells}</tr>")

    title = ", ".join(series_names)
    legend = _legend_html(series_names, palette)
    axis = _axis_labels_html([row[0] if row else "" for row in rows])
    return (
        f'<div id="{wid}" class="ts-line-chart" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)} {_line_chart_style(wid, bounds)}</style>'
        f'{_chart_title(title)}'
        f'{legend}'
        f'<table class="charts-css line multiple show-labels show-data-on-hover'
        f' show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table>{axis}</div>"
    )


# ---------------------------------------------------------------------------
# Pie chart
# ---------------------------------------------------------------------------

def _render_pie(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    weights, total, faults = pie_weights(row[1] if len(row) > 1 else None for row in rows)
    if faults or not total:
        return ""
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])

    wid = _wrapper_id()
    size_css = _SIZE_MAP.get(size, _SIZE_MAP["md"])
    body = []
    cumulative = 0.0
    title = columns[1] if len(columns) > 1 else ""

    for i, (row, weight) in enumerate(zip(rows, weights)):
        label = _esc(row[0])
        raw = row[1] if len(row) > 1 else None
        fraction = weight / total
        start = round(cumulative, 4)
        end = round(cumulative + fraction, 4)
        color = colors[i % len(colors)]
        body.append(
            f'<tr><th scope="row">{label}</th>'
            f'<td style="--start: {start}; --end: {end}; --color: {color}">'
            f'<span class="data">{_esc(value_label(title, raw))}</span></td></tr>'
        )
        cumulative += fraction

    dim_labels = [str(r[0]) for r in rows]
    legend = _legend_html(dim_labels, palette)
    return (
        f'<div id="{wid}" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)}</style>'
        f'{_chart_title(title)}'
        f'<table class="charts-css pie">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table>"
        f'{legend}'
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Multi-measure bar charts (grouped / stacked)
# ---------------------------------------------------------------------------

def _signed_column_chart(
    category: str,
    series: list[str],
    labels: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
    *,
    stacked: bool = False,
    title: str | None = None,
) -> str:
    title = title or ", ".join(series)
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])
    return (
        _chart_title(title) + _legend_html(series, palette)
        + render_signed_columns(category, series, labels, rows, colors, size, value_label, stacked=stacked)
    )


def _render_multi_column(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
    *,
    stacked: bool = False,
) -> str:
    measure_indices = _available_measure_indices(columns, rows)
    if not measure_indices:
        return ""

    measure_names = [columns[i] for i in measure_indices]
    if any(
        (number := plot_number(row[index])) is not None and number < 0
        for row in rows for index in measure_indices if index < len(row)
    ):
        return _signed_column_chart(
            columns[0], measure_names, [row[0] if row else "" for row in rows],
            [[row[index] if index < len(row) else None for index in measure_indices] for row in rows],
            palette, size, value_label, stacked=stacked,
        )
    if not stacked and _measure_scales_are_incompatible(rows, measure_indices):
        return _render_split_measure_columns(columns, rows, measure_indices, palette, size, value_label)

    if stacked:
        max_val = max(
            (sum(abs(n) for i in measure_indices
                 if len(row) > i and (n := plot_number(row[i])) is not None)
             for row in rows),
            default=1,
        ) or 1
    else:
        all_vals = [
            abs(n)
            for row in rows for i in measure_indices
            if len(row) > i and (n := plot_number(row[i])) is not None
        ]
        max_val = max(all_vals, default=1) or 1

    if not math.isfinite(max_val):
        return ""
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])
    wid = _wrapper_id()
    size_css = _SIZE_MAP.get(size, _SIZE_MAP["md"])
    body = []

    for row in rows:
        label = _esc(row[0])
        cells = f'<th scope="row">{label}</th>'
        for ci, col_idx in enumerate(measure_indices):
            raw = row[col_idx] if len(row) > col_idx else None
            val = plot_number(raw)
            if val is None:
                cells += _chart_gap(columns[col_idx], raw, value_label)
                continue
            norm = round(abs(val) / max_val, 4)
            cells += (
                f'<td style="--size: {norm}; --color: {colors[ci % len(colors)]}">'
                f'<span class="data">{_esc(value_label(columns[col_idx], raw))}</span></td>'
            )
        body.append(f"<tr>{cells}</tr>")

    modifier = "multiple stacked" if stacked else "multiple"
    title = ", ".join(measure_names)
    legend = _legend_html(measure_names, palette)
    return (
        f'<div id="{wid}" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)}</style>'
        f'{_chart_title(title)}'
        f'{legend}'
        f'<table class="charts-css column {modifier} show-labels show-data-on-hover'
        f' data-spacing-5 show-primary-axis show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table></div>"
    )


def _measure_scales_are_incompatible(
    rows: list[list[Any]],
    measure_indices: list[int],
) -> bool:
    maxima: list[float] = []
    for col_idx in measure_indices:
        vals = [
            abs(n)
            for row in rows
            if len(row) > col_idx and (n := plot_number(row[col_idx])) is not None and n != 0
        ]
        if vals:
            maxima.append(max(vals))
    if len(maxima) < 2:
        return False
    smallest = min(maxima)
    largest = max(maxima)
    return smallest > 0 and largest / smallest >= 100


def _render_split_measure_columns(
    columns: list[str],
    rows: list[list[Any]],
    measure_indices: list[int],
    palette: str,
    size: str,
    value_label: _ValueLabel,
) -> str:
    chart_parts = []
    for col_idx in measure_indices:
        measure_rows = [
            [row[0] if row else "", row[col_idx] if len(row) > col_idx else None]
            for row in rows
        ]
        chart_parts.append(_render_column(
            [columns[0], columns[col_idx]], measure_rows, palette, size, value_label,
        ))
    return (
        '<div class="multi-measure-split-charts" '
        'data-renderer="split_grouped_bar" '
        'style="display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px">'
        + "".join(chart_parts)
        + "</div>"
    )


def _is_long_form_stack(columns: list[str], rows: list[list[Any]]) -> bool:
    if len(columns) < 3 or not rows:
        return False
    primary_numeric = any(plot_number(row[0]) is not None for row in rows if len(row) > 0)
    series_numeric = any(plot_number(row[1]) is not None for row in rows if len(row) > 1)
    values = [plot_number(row[2]) for row in rows if len(row) > 2]
    return not primary_numeric and not series_numeric and any(value is not None for value in values)


def _build_long_form_pivot_entries(
    primary_members: list[tuple[str, str]],
    series_members: list[tuple[str, str]],
    rows: list[list[Any]],
) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]] | None:
    pivot: dict[str, dict[str, Any]] = {}
    primary_labels: dict[str, str] = {}
    series_labels: dict[str, str] = {}
    for (primary, label), (series, series_label), row in zip(primary_members, series_members, rows):
        if len(row) < 2:
            continue
        bucket = pivot.setdefault(primary, {})
        if series in bucket:
            return None
        primary_labels[primary], series_labels[series] = label, series_label
        bucket[series] = row[2] if len(row) >= 3 else None
    return primary_labels, series_labels, pivot


def _long_form_pivot(
    columns: list[str], rows: list[list[Any]], chart_members: ResultMembers | None,
) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]] | None:
    primary_members = column_members(columns[0], [row[0] if row else None for row in rows], chart_members)
    series_members = column_members(columns[1], [row[1] if len(row) > 1 else None for row in rows], chart_members)
    direct = _build_long_form_pivot_entries(primary_members, series_members, rows)
    if direct is not None:
        return direct

    extra_dims = [
        column for column, entries in (chart_members or {}).items()
        if column not in {columns[0], columns[1]} and len(entries) == len(rows)
    ]
    if not extra_dims:
        return None
    full_members: ResultMembers = {
        columns[1]: (chart_members or {}).get(columns[1])
        or wire_members([(row[1] if len(row) > 1 else None,) for row in rows]),
        **{column: chart_members[column] for column in extra_dims},
    }
    combined_series = [
        (member["key"], member["label"])
        for member in combined_members([columns[1], *extra_dims], full_members)
    ]
    return _build_long_form_pivot_entries(primary_members, combined_series, rows)


def _render_stacked_long(
    columns: list[str],
    rows: list[list[Any]],
    palette: str,
    size: str,
    value_label: _ValueLabel,
    chart_members: ResultMembers | None = None,
) -> str:
    pivoted = _long_form_pivot(columns, rows, chart_members)
    if pivoted is None:
        return ""
    primary_labels, series_labels, pivot = pivoted
    if not primary_labels or not series_labels:
        return ""

    if any(
        (number := plot_number(value)) is not None and number < 0
        for row in pivot.values() for value in row.values()
    ):
        return _signed_column_chart(
            columns[0], list(series_labels.values()), list(primary_labels.values()),
            [[pivot[primary].get(series) for series in series_labels] for primary in primary_labels],
            palette, size, lambda _series, value: value_label(columns[2], value),
            stacked=True, title=columns[2],
        )
    max_val = max(
        (
            sum(number for value in pivot[primary].values() if (number := plot_number(value)) is not None)
            for primary in primary_labels
        ),
        default=1,
    ) or 1
    if not math.isfinite(max_val):
        return ""
    colors = _PALETTES.get(palette, _PALETTES["tessallite"])
    wid = _wrapper_id()
    size_css = _SIZE_MAP.get(size, _SIZE_MAP["md"])
    body = []
    title = columns[2]
    for primary, primary_label in primary_labels.items():
        cells = f'<th scope="row">{_esc(primary_label)}</th>'
        for ci, (series, series_label) in enumerate(series_labels.items()):
            raw = pivot[primary].get(series)
            val = plot_number(raw)
            if val is None:
                cells += _chart_gap(title, raw, value_label)
                continue
            norm = round(abs(val) / max_val, 4)
            cells += (
                f'<td data-series="{_esc(series_label)}" style="--size: {norm}; --color: {colors[ci % len(colors)]}">'
                f'<span class="data">{_esc(value_label(title, raw))}</span></td>'
            )
        body.append(f"<tr>{cells}</tr>")

    legend = _legend_html(list(series_labels.values()), palette)
    return (
        f'<div id="{wid}" style="{size_css}">'
        f'<style>{_palette_style(palette, wid)}</style>'
        f'{_chart_title(title)}'
        f'{legend}'
        f'<table class="charts-css column multiple stacked show-labels show-data-on-hover'
        f' data-spacing-5 show-primary-axis show-4-secondary-axes">'
        f"<caption>{_esc(title)}</caption>"
        f"<tbody>{''.join(body)}</tbody>"
        f"</table></div>"
    )


def _build_pivot_table(
    columns: list[str],
    rows: list[list[Any]],
    measure_formats: dict[str, str | None] | None,
    currency_code: str,
    chart_members: ResultMembers | None = None,
) -> str:
    pivoted = _long_form_pivot(columns, rows, chart_members)
    if pivoted is None:
        return _build_table(columns, rows, measure_formats, currency_code, chart_members=chart_members)
    primary_labels, series_labels, pivot = pivoted
    measure_format = (measure_formats or {}).get(columns[2])
    primary_title = columns[0]
    header = f"<th>{_esc(primary_title)}</th>" + "".join(
        f"<th>{_esc(label)}</th>" for label in series_labels.values()
    )
    body = []
    for primary, label in primary_labels.items():
        cells = f"<td>{_esc(label)}</td>"
        for series in series_labels:
            value = pivot[primary].get(series)
            label = _display_cell(value, measure_format, currency_code)
            cells += f"<td>{_esc(label)}</td>"
        body.append(f"<tr>{cells}</tr>")
    return (
        '<table class="matrix-pivot-table" style="border-collapse:collapse;font-size:12px;margin-top:8px;width:100%">'
        f"<thead><tr>{header}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody>"
        "</table>"
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _label_first_column(
    column: str, rows: list[list[Any]], chart_members: ResultMembers | None,
) -> list[list[Any]]:
    members = column_members(column, [row[0] if row else None for row in rows], chart_members)
    return [[label, *row[1:]] for (_, label), row in zip(members, rows)]


def _collapse_dims(
    columns: list[str],
    rows: list[list[Any]],
    chart_members: ResultMembers | None,
) -> tuple[list[str], list[list[Any]]]:
    """Collapse multiple dimension columns into a single label column.

    Single-series renderers (bar, h_bar, line, pie) expect [label, value].
    When a result has 3+ columns with multiple leading non-numeric dims,
    join them into one label so the renderer gets the right shape.
    """
    if len(columns) <= 2:
        return columns, rows

    measure_indices = []
    for idx, column in enumerate(columns):
        if column in (chart_members or {}):
            continue
        nums = [plot_number(row[idx]) for row in rows if idx < len(row) and row[idx] is not None]
        if nums and all(n is not None for n in nums):
            measure_indices.append(idx)

    dim_indices = [i for i in range(len(columns)) if i not in measure_indices]

    if len(dim_indices) <= 1 or len(measure_indices) == 0:
        return columns, rows

    new_label = " / ".join(columns[i] for i in dim_indices)
    new_columns = [new_label] + [columns[i] for i in measure_indices]
    new_rows = []
    dim_columns = [columns[index] for index in dim_indices]
    members = {
        column: (chart_members or {}).get(column)
        or wire_members([(row[index] if index < len(row) else None,) for row in rows])
        for column, index in zip(dim_columns, dim_indices)
    }
    for row, member in zip(rows, combined_members(dim_columns, members)):
        vals = [row[i] if i < len(row) else None for i in measure_indices]
        new_rows.append([member["label"]] + vals)
    return new_columns, new_rows


def render_chart(
    chart_type: str | None,
    columns: list[str],
    rows: list[list[Any]],
    palette: str = "default",
    size: str = "md",
    include_table: bool = True,
    *,
    measure_formats: dict[str, str | None] | None = None,
    currency_code: str = "",
    binding: dict[str, str] | None = None,
    chart_members: ResultMembers | None = None,
    table_columns: list[str] | None = None,
    table_rows: list[list[Any]] | None = None,
) -> str:
    if not rows or not columns:
        return ""

    def table() -> str:
        return _build_table(
            table_columns or columns,
            table_rows if table_rows is not None else rows,
            measure_formats,
            currency_code,
            chart_members=chart_members,
        )

    if not chart_type:
        return table() if include_table else ""

    def value_label(column: str, value: Any) -> str:
        return _display_cell(value, (measure_formats or {}).get(column), currency_code)

    ambiguous_long_projection = False
    try:
        if chart_type == "kpi":
            if len(columns) > 1 and len(rows) == 1:
                chart_html = _render_multi_kpi(columns, rows[0], value_label)
            else:
                value = rows[0][-1] if rows and rows[0] else ""
                chart_html = _render_kpi(value_label(columns[-1], value))
            table_html = table() if include_table else ""
            return chart_html + table_html

        long_stack = chart_type == "stacked_bar" and (
            (binding or {}).get("series") == columns[1] if len(columns) > 1 and binding
            else _is_long_form_stack(columns, rows)
        )
        if chart_type in {"bar", "h_bar", "line", "pie"}:
            c, r = _collapse_dims(columns, rows, chart_members)
            if c is columns:
                r = _label_first_column(c[0], r, chart_members)
            draw = {"bar": _render_column, "h_bar": _render_bar, "line": _render_line, "pie": _render_pie}
            chart_html = draw[chart_type](c, r, palette, size, value_label)
        elif chart_type == "multi_line":
            ambiguous_long_projection = len(columns) >= 2 and _long_form_pivot(columns, rows, chart_members) is None
            chart_html = "" if ambiguous_long_projection else _render_multi_line(
                columns, rows, palette, size, value_label, chart_members,
            )
        elif chart_type == "multi_line_wide":
            chart_html = _render_multi_line_wide(columns, _label_first_column(columns[0], rows, chart_members), palette, size, value_label)
        elif long_stack:
            ambiguous_long_projection = len(columns) >= 2 and _long_form_pivot(columns, rows, chart_members) is None
            chart_html = "" if ambiguous_long_projection else _render_stacked_long(
                columns, rows, palette, size, value_label, chart_members,
            )
        elif chart_type in {"grouped_bar", "stacked_bar"}:
            chart_html = _render_multi_column(
                columns, _label_first_column(columns[0], rows, chart_members), palette, size, value_label,
                stacked=chart_type == "stacked_bar",
            )
        else:
            return table()

    except Exception:
        return table()

    if not chart_html:
        if ambiguous_long_projection:
            return _chart_unavailable_notice(_AMBIGUOUS_PROJECTION_NOTICE) + table()
        return table()

    table_html = ""
    if include_table:
        if long_stack:
            table_html = _build_pivot_table(columns, rows, measure_formats, currency_code, chart_members)
        else:
            table_html = table()
    return chart_html + table_html
