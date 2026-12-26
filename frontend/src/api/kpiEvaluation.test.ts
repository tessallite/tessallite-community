import { describe, expect, it } from "vitest";
import { kpiEvaluationForDisplay } from "./kpiEvaluation";
import type { KpiEvaluateWireResponse } from "./types";

describe("exact KPI response presentation", () => {
  it("converts chart coordinates and retains exact server labels", () => {
    const wire = {
      value: "9007199254740993.125", target: "9007199254740993.125",
      trend_pct: "0.125", trend_pct_normalised: "-0.125", goal: "9007199254740993.125",
      value_str: "9007199254740993.125", formatted_value: "9,007,199,254,740,993.12",
    } as KpiEvaluateWireResponse;
    const result = kpiEvaluationForDisplay(wire);
    expect(typeof result.value).toBe("number");
    expect(result.trend_pct).toBe(0.125);
    expect(result.trend_pct_normalised).toBe(-0.125);
    expect(result.formatted_value).toBe(wire.formatted_value);
    expect(result.value_str).toBe(wire.value_str);
  });
  it("preserves NULL and numeric controls", () => {
    const result = kpiEvaluationForDisplay({value: null, target: 0, goal: null,
      trend_pct: null, trend_pct_normalised: 0} as KpiEvaluateWireResponse);
    expect(result.value).toBeNull();
    expect(result.target).toBe(0);
    expect(result.goal).toBeNull();
    expect(result.trend_pct).toBeNull();
    expect(result.trend_pct_normalised).toBe(0);
  });
});
