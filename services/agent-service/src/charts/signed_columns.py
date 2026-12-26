"""Signed bar coordinates for HTML charts with a shared zero baseline."""
from collections.abc import Callable
from html import escape
from typing import Any

from src.charts.coordinates import line_coordinate, plot_number, zero_based_line_bounds


def render_signed_columns(
    category: str,
    series: list[str],
    labels: list[str],
    rows: list[list[Any]],
    colors: list[str],
    size: str,
    value_label: Callable[[str, Any], str],
    *,
    stacked: bool,
) -> str:
    numbers = [[plot_number(value) for value in row] for row in rows]
    # Scale before summing so even a stack of near-maximum floats has
    # a finite plotting range. The displayed values still come from rows.
    scale = max(abs(value) for row in numbers for value in row if value is not None) or 1.0
    segments = []
    for row in numbers:
        positive = negative = 0.0
        positions = []
        for value in row:
            if value is None:
                positions.append(None)
                continue
            start = (negative if value < 0 else positive) if stacked else 0.0
            end = start + value / scale
            positions.append((start, end))
            if value < 0:
                negative = end
            else:
                positive = end
        segments.append(positions)

    bounds = zero_based_line_bounds(
        end for row in segments for segment in row if segment is not None for end in segment
    )
    height = {"sm": 200, "md": 300, "lg": 400}.get(size, 300)
    plot_height = height - 42
    group_width = max(72, 16 * len(series)) if not stacked else 72
    width = group_width * len(rows)
    bar_width = group_width * 0.76 / (1 if stacked else len(series))

    def y_at(value: float) -> float:
        return 6 + (1 - line_coordinate(value, bounds)) * plot_height

    baseline = y_at(0)
    output = [
        '<div style="overflow-x:auto">',
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{escape(", ".join(series))} by {escape(category)}" '
        f'style="display:block;min-width:{width}px;width:100%;height:{height}px">',
        f'<line x1="0" x2="{width}" y1="{baseline:.4f}" y2="{baseline:.4f}" stroke="#333" />',
    ]
    for index, (label, row, positions) in enumerate(zip(labels, rows, segments)):
        x_mid = (index + 0.5) * group_width
        for series_index, (name, raw, position) in enumerate(zip(series, row, positions)):
            if position is None:
                continue
            start, end = map(y_at, position)
            x = x_mid - 0.38 * group_width + (0 if stacked else series_index * bar_width)
            display = escape(value_label(name, raw))
            output.append(
                f'<rect data-series="{escape(name)}" x="{x:.4f}" y="{min(start, end):.4f}" '
                f'width="{bar_width:.4f}" height="{abs(end - start):.4f}" '
                f'fill="{colors[series_index % len(colors)]}">'
                f'<title>{escape(label)} · {escape(name)}: {display}</title></rect>'
            )
        output.append(
            f'<text x="{x_mid:.4f}" y="{height - 18}" text-anchor="middle" font-size="11">'
            f'{escape(label)}</text>'
        )
    output.append('</svg></div>')
    return "".join(output)
