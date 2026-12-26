/**
 * Value-axis bounds for every chart, computed from the returned values only.
 *
 * One-sided data starts at zero. The other ends are padded by a fixed share of
 * the range on each side and rounded outward to a "nice" step (1, 2, 2.5 or
 * 5 times a power of ten). The result is deterministic: the same values
 * always give the same axis. Empty or constant data falls back to an axis
 * that includes 0. The padding share, the step set and the target tick count
 * live in axisBounds.json.
 *
 * Bounds change only where the axis starts and ends; the plotted values are
 * never altered.
 */
import config from "./axisBounds.json";

export interface ValueAxisBounds {
  min: number;
  max: number;
  interval: number;
}

/** Smallest nice step at least ``raw`` (1, 2, 2.5 or 5 x 10^k). */
function niceStep(raw: number): number {
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  for (const step of config.niceSteps) {
    if (step * magnitude >= raw) return step * magnitude;
  }
  return 10 * magnitude;
}

// Avoid 0.30000000000000004-style tick labels from repeated float steps.
function clean(value: number): number {
  return Number.parseFloat(value.toPrecision(12));
}

function boundsAround(low: number, high: number): ValueAxisBounds {
  const step = niceStep((high - low) / config.targetTicks);
  return {
    min: Math.min(low, Math.floor(low / step) * step),
    max: Math.max(high, Math.ceil(high / step) * step),
    interval: clean(step),
  };
}

export function valueAxisBounds(values: ReadonlyArray<number | null | undefined>): ValueAxisBounds | null {
  const finite = values.filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  if (finite.length === 0) return null;
  const min = Math.min(...finite);
  const max = Math.max(...finite);
  if (min === max) {
    // Constant data has no range to pad: show it against 0.
    if (min === 0) return null;
    return boundsAround(Math.min(0, min), Math.max(0, max));
  }
  const pad = (max - min) * config.padRatio;
  return boundsAround(min >= 0 ? 0 : min - pad, max <= 0 ? 0 : max + pad);
}

/**
 * The extents a stacked series actually reaches: per category, the sum of its
 * positive values and the sum of its negative values.
 */
export function stackedExtents(series: ReadonlyArray<ReadonlyArray<number | null | undefined>>): number[] {
  const length = Math.max(0, ...series.map((s) => s.length));
  const extents: number[] = [];
  for (let i = 0; i < length; i++) {
    let positive = 0;
    let negative = 0;
    let seen = false;
    for (const s of series) {
      const v = s[i];
      if (typeof v !== "number" || !Number.isFinite(v)) continue;
      seen = true;
      if (v >= 0) positive += v;
      else negative += v;
    }
    if (seen) extents.push(positive, negative);
  }
  return extents;
}

/** ECharts value-axis fields for the given values; empty when no data. */
export function valueAxisRange(values: ReadonlyArray<number | null | undefined>): Partial<ValueAxisBounds> {
  return valueAxisBounds(values) ?? {};
}
