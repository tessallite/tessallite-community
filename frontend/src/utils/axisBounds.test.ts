import { describe, it, expect } from "vitest";
import { stackedExtents, valueAxisBounds } from "@tessallite/shared-ui/utils/axisBounds";

// Every chart value axis takes its bounds from the returned values: the
// range padded by 10% each side, rounded outward to a 1 / 2 / 2.5 / 5 x 10^k
// step. Empty or constant data falls back to an axis that includes 0.
describe("value-axis bounds", () => {
  it.each([[97, 103, 110], [0, 1, 100], [1, 2, 100]])(
    "anchors one-sided values at zero for %s, %s and %s", (...values) => {
      expect(valueAxisBounds(values)?.min).toBe(0);
      expect(valueAxisBounds(values.map(value => -value))?.max).toBe(0);
    },
  );

  it("spans both signs for mixed data", () => {
    // Range 70, pad 7 -> [-27, 57]; step 84 / 5 = 16.8 -> 20.
    expect(valueAxisBounds([-20, 50])).toEqual({ min: -40, max: 60, interval: 20 });
  });

  it("uses decimal steps for small values without float noise", () => {
    // Range 0.3, pad 0.03 -> [0, 0.43]; step 0.086 -> 0.1.
    expect(valueAxisBounds([0.1, 0.25, 0.4])).toEqual({ min: 0, max: 0.5, interval: 0.1 });
  });

  it("shows constant data against zero", () => {
    expect(valueAxisBounds([5, 5, 5])).toEqual({ min: 0, max: 5, interval: 1 });
    expect(valueAxisBounds([-8])).toEqual({ min: -8, max: 0, interval: 2 });
  });

  it("leaves the axis to the chart default when there is nothing to fit", () => {
    expect(valueAxisBounds([])).toBeNull();
    expect(valueAxisBounds([null, undefined])).toBeNull();
    expect(valueAxisBounds([0, 0])).toBeNull();
  });

  it("is deterministic and never excludes a value", () => {
    const values = [1234, 1250, 1301, 1288, 1197];
    const first = valueAxisBounds(values)!;
    expect(valueAxisBounds([...values].reverse())).toEqual(first);
    expect(Math.min(...values)).toBeGreaterThanOrEqual(first.min);
    expect(Math.max(...values)).toBeLessThanOrEqual(first.max);
  });

  it("fits stacked bars to their per-category positive and negative sums", () => {
    expect(stackedExtents([[10, -5, null], [20, -5, 4]])).toEqual([30, 0, 0, -10, 4, 0]);
  });
});

it.each([
  [1000000000001, 1000000000002],
  [-1000000000002, -1000000000001],
])("F3: contains large values separated by a small range: %s, %s", (low, high) => {
  const bounds = valueAxisBounds([low, high])!;
  expect(bounds.min).toBeLessThanOrEqual(low);
  expect(bounds.max).toBeGreaterThanOrEqual(high);
  expect(bounds.min).toBeLessThan(bounds.max);
  expect(bounds.interval).toBeGreaterThan(0);
});
