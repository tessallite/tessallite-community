import type { CustomSeriesOption, ScatterSeriesOption } from "echarts";
import type { KpiPlotBand, KpiThresholdBand } from "../../api/types";
import { palette } from "../../theme/tokens";
import { scaleExactDecimalText } from "../../utils/exactDecimal";

interface TrackRange {
  min: number;
  max: number;
  color: string;
  radius?: number[];
}

/** Plot ranges on the single-category track using their actual axis coordinates. */
export function trackRangeSeries(
  ranges: TrackRange[],
  heightFraction: number,
  style: {
    opacity?: number;
    stroke?: string;
    lineWidth?: number;
    shadowBlur?: number;
    shadowColor?: string;
    shadowOffsetY?: number;
  } = {},
): CustomSeriesOption {
  return {
    type: "custom",
    silent: true,
    data: ranges.map(({ min, max }) => [min, max, 0]),
    encode: { x: [0, 1], y: 2 },
    renderItem: (params, api) => {
      const [left, center] = api.coord([api.value(0), api.value(2)]);
      const [right] = api.coord([api.value(1), api.value(2)]);
      const { height: plotHeight } = params.coordSys as { type: string; height: number };
      const height = plotHeight * heightFraction;
      const range = ranges[params.dataIndex];
      return {
        type: "rect",
        shape: { x: left, y: center - height / 2, width: right - left, height, r: range.radius },
        enterFrom: { shape: { width: 0 } },
        style: { fill: range.color, ...style },
      };
    },
  };
}

/** Exact readings at chart coordinates, with a fallback for older responses. */
export function bandBoundaryLabels(
  bands: KpiPlotBand[],
  scaleMin: number,
  scaleMax: number,
  scaleExponent?: number | null,
): Map<number, string> {
  const exact = new Map<number, string>();
  for (const band of bands) {
    if (band.min !== null && band.min_text != null) exact.set(band.min, formatScoreText(band.min_text));
    if (band.max !== null && band.max_text != null) exact.set(band.max, formatScoreText(band.max_text));
  }
  // Exact labels describe real boundaries. Open ends only provide plot padding.
  const values = exact.size ? [...exact.keys()] : bands.flatMap((band) => [
    band.min ?? scaleMin, band.max ?? scaleMax,
  ]);
  return new Map(values.filter((v) => v >= scaleMin && v <= scaleMax)
    .sort((a, b) => a - b)
    .map((v) => [v, exact.get(v) ?? fmtBoundary(v, scaleExponent)]));
}

export function formatScoreText(text: string): string {
  const exponent = Number(/e([+-]?\d+)$/i.exec(text)?.[1]);
  if (exponent >= -6 && exponent <= 20) return scaleExactDecimalText(text, 0) ?? text;

  // Shorten trailing decimal zeros without parsing the score as a double.
  return text.replace(/(\.\d*?[1-9])0+(?=e|$)|\.0+(?=e|$)/gi, "$1").replace(/e\+?/i, "e");
}

export function formatTrackScore(score: string | null | undefined, value: number, scaleExponent?: number | null): string {
  if (score != null) return formatScoreText(score);
  if (scaleExponent != null && value !== 0) {
    const [mantissa, exponent] = value.toExponential().split("e");
    return formatScoreText(`${mantissa}e${Number(exponent) + scaleExponent}`);
  }
  return value.toLocaleString(undefined, { maximumSignificantDigits: 21 });
}

export function fmtBoundary(v: number, scaleExponent?: number | null): string {
  if (scaleExponent != null && v !== 0) {
    // Shift the label's exponent as text so the original units can exceed
    // JavaScript's finite numeric range.
    const [mantissa, exponent] = v.toExponential(2).split("e");
    return `${mantissa}e${Number(exponent) + scaleExponent}`;
  }
  if (Number.isInteger(v)) return String(v);
  const abs = Math.abs(v);
  return abs < 10 ? v.toFixed(2).replace(/0$/, "") : v.toFixed(1);
}

export function deriveScale(bands: KpiThresholdBand[]): {
  scaleMin: number;
  scaleMax: number;
} {
  const boundaries: number[] = [];
  for (const b of bands) {
    if (b.min !== null && b.min !== undefined) boundaries.push(b.min);
    if (b.max !== null && b.max !== undefined) boundaries.push(b.max);
  }
  if (boundaries.length === 0) return { scaleMin: 0, scaleMax: 100 };

  let scaleMin = Math.min(...boundaries);
  let scaleMax = Math.max(...boundaries);

  const sorted = [...bands].sort(
    (a, b) => (a.min ?? -Infinity) - (b.min ?? -Infinity),
  );
  const range = scaleMax - scaleMin || 1;

  const hasOpenMin = sorted[0]?.min === null || sorted[0]?.min === undefined;
  const hasOpenMax =
    sorted[sorted.length - 1]?.max === null ||
    sorted[sorted.length - 1]?.max === undefined;

  if (hasOpenMin) {
    // Keep the first finite edge inside the plot even when it is zero.
    const padding = Math.max(range * 0.5, Math.abs(scaleMin) * Number.EPSILON, Number.MIN_VALUE);
    scaleMin = Math.min(0, scaleMin - padding);
  }
  if (hasOpenMax) {
    // F-017-06 / Bug-5341: an open-ended top band (e.g. "On Track" [1.0, ∞) on a
    // ratio scale) must occupy a visible lane, not a sliver. The headroom must be
    // based on the EFFECTIVE range after the open-min expansion — not the bare
    // boundary span. For ratio bands [_, 0.8][0.8, 1.0][1.0, ∞) the boundary span
    // is only 0.2, so range*0.25 = 0.05 collapsed the top band to ~4% of the bar,
    // making an on-target (green) KPI read mostly-red and crowding the axis
    // labels at the right. Using the post-open-min range (0 → 1.0) gives a
    // proportionate top lane that agrees with the green status badge.
    const effectiveRange = scaleMax - scaleMin || 1;
    scaleMax += Math.max(effectiveRange * 0.25, Math.abs(scaleMax) * Number.EPSILON, Number.MIN_VALUE);
  }

  if (scaleMin >= scaleMax) scaleMax = scaleMin + 100;
  return { scaleMin, scaleMax };
}

/** Fit the score on a horizontal track while keeping finite band edges in place. */
export function deriveBandTrack(
  bands: KpiThresholdBand[],
  value: number | null,
  saturation?: "below" | "above" | null,
) {
  let { scaleMin, scaleMax } = deriveScale(bands);
  let position = value !== null && Number.isFinite(value) ? value : null;
  let overflow: "below" | "above" | null = null;
  if (position !== null) {
    const span = scaleMax - scaleMin;
    const firstEdge = bands[0]?.min;
    const lastEdge = bands[bands.length - 1]?.max;
    overflow = saturation ?? (
      position < scaleMin - span ? "below" : position > scaleMax + span ? "above" : null
    );
    if (overflow === "below") {
      position = firstEdge == null ? scaleMin : scaleMin - span * 0.05;
    } else if (overflow === "above") {
      position = lastEdge == null ? scaleMax : scaleMax + span * 0.05;
    }

    const visibleMin = Math.min(scaleMin, position);
    const visibleMax = Math.max(scaleMax, position);
    const padding = Math.max(
      (visibleMax - visibleMin) * 0.05,
      Math.max(Math.abs(visibleMin), Math.abs(visibleMax)) * Number.EPSILON,
      Number.MIN_VALUE,
    );
    // A one-step separation in the score can disappear when converted to pixels.
    // Give indicators near a finite outer edge the same clearance on both sides.
    if (firstEdge != null && position < firstEdge) {
      position = Math.min(position, firstEdge - padding);
    } else if (lastEdge != null && position >= lastEdge) {
      position = Math.max(position, lastEdge + padding);
    }
    if (position < scaleMin) scaleMin = position - padding;
    if (position > scaleMax || (position === scaleMax && overflow === null)) {
      scaleMax = position + padding;
    }
  }

  const ranges: TrackRange[] = bands.map((band) => ({
    min: band.min ?? scaleMin,
    max: band.max ?? scaleMax,
    color: band.color,
  }));
  const firstEdge = ranges[0]?.min ?? scaleMin;
  const lastEdge = ranges[ranges.length - 1]?.max ?? scaleMax;
  if (scaleMin < firstEdge) {
    ranges.unshift({ min: scaleMin, max: firstEdge, color: palette.slateBorder });
  }
  if (lastEdge < scaleMax) {
    ranges.push({ min: lastEdge, max: scaleMax, color: palette.slateBorder });
  }
  return { scaleMin, scaleMax, position, ranges, overflow };
}

export function bandTrackOverflowMarker(position: number, overflow: "below" | "above"): ScatterSeriesOption {
  return {
    type: "scatter",
    data: [[position, 0]],
    symbol: "triangle",
    symbolRotate: overflow === "above" ? -90 : 90,
    symbolSize: 12,
    clip: false,
    itemStyle: { color: palette.charcoal, borderColor: palette.white, borderWidth: 1 },
    z: 25,
    silent: true,
  };
}
