import { describe, expect, it } from "vitest";
import {
  buildExpression,
  buildTargetExpression,
  extractMeasureReferences,
  movingWindowSize,
  movingWindowInputs,
  rewriteMeasureReferences,
} from "./expressionBuilder";
import { EMPTY_FORM } from "./types";

describe("moving-window expression", () => {
  const measures = [{ id: "m1", name: "Revenue" }];
  const form = {
    ...EMPTY_FORM,
    kpi_type: "moving_window" as const,
    primaryMeasure: "m1",
    trend_period: "month",
  };

  it("takes its window from the window field, not the sparkline length", () => {
    const expression = buildExpression({ ...form, window_size: "6", trend_sparkline_periods: "24" }, measures);
    expect(expression).toBe('moving_avg(measure("Revenue"), "month", literal(6))');
  });

  it("reads the window back from a saved expression", () => {
    expect(movingWindowSize('moving_avg(measure("Revenue"), "month", literal(6))')).toBe("6");
    expect(movingWindowSize('measure("Revenue")')).toBeNull();
    expect(movingWindowSize('moving_avg(safe_div(measure("A"), measure("B")), "month", literal(6))')).toBe("6");
  });
});

describe("extractMeasureReferences", () => {
  it("extracts a single measure reference", () => {
    expect(extractMeasureReferences('measure("Revenue")')).toEqual(["Revenue"]);
  });

  it("extracts multiple unique references", () => {
    const expr = 'safe_div(measure("Gross Profit"), measure("Revenue"))';
    expect(extractMeasureReferences(expr)).toEqual(["Gross Profit", "Revenue"]);
  });

  it("deduplicates repeated references", () => {
    const expr = 'measure("Revenue") + measure("Revenue")';
    expect(extractMeasureReferences(expr)).toEqual(["Revenue"]);
  });

  it("returns empty array for expressions without measure()", () => {
    expect(extractMeasureReferences("literal(42)")).toEqual([]);
    expect(extractMeasureReferences("")).toEqual([]);
  });

  it("handles nested function calls", () => {
    const expr = 'pct_change(measure("Sales"), "month")';
    expect(extractMeasureReferences(expr)).toEqual(["Sales"]);
  });

  it("handles measure names with spaces and hyphens", () => {
    const expr = 'measure("Revenue-Net Amount")';
    expect(extractMeasureReferences(expr)).toEqual(["Revenue-Net Amount"]);
  });

  it("handles whitespace around the measure name", () => {
    const expr = 'measure(  "Cost"  )';
    expect(extractMeasureReferences(expr)).toEqual(["Cost"]);
  });
});

describe("rewriteMeasureReferences", () => {
  it("rewrites a single reference", () => {
    const result = rewriteMeasureReferences(
      'measure("Revenue")',
      { Revenue: "Total_Sales" },
    );
    expect(result).toBe('measure("Total_Sales")');
  });

  it("rewrites multiple references", () => {
    const result = rewriteMeasureReferences(
      'safe_div(measure("Gross Profit"), measure("Revenue"))',
      { "Gross Profit": "GP_Amount", Revenue: "Net_Revenue" },
    );
    expect(result).toBe('safe_div(measure("GP_Amount"), measure("Net_Revenue"))');
  });

  it("leaves unmapped references unchanged", () => {
    const result = rewriteMeasureReferences(
      'safe_div(measure("A"), measure("B"))',
      { A: "Mapped_A" },
    );
    expect(result).toBe('safe_div(measure("Mapped_A"), measure("B"))');
  });

  it("does nothing with empty mapping", () => {
    const expr = 'measure("Revenue")';
    expect(rewriteMeasureReferences(expr, {})).toBe(expr);
  });

  it("handles names with special regex characters", () => {
    const result = rewriteMeasureReferences(
      'measure("Cost (USD)")',
      { "Cost (USD)": "Expenses" },
    );
    expect(result).toBe('measure("Expenses")');
  });
});


describe("wizard formula ownership", () => {
  it("round-trips quoted measure names through the wizard pattern", () => {
    const expression = buildExpression({ ...EMPTY_FORM, kpi_type: "moving_window", primaryMeasure: "m",
      calculation_grain: "quarter", window_size: "6" }, [{ id: "m", name: 'Net "Revenue"' }]);
    expect(movingWindowInputs(expression)).toEqual({ measureName: 'Net "Revenue"', grain: "quarter", windowSize: "6" });
  });
  it("does not claim nested or arithmetic custom moving-window formulas", () => {
    expect(movingWindowInputs('moving_avg(safe_div(measure("A"), measure("B")), "month", literal(6))')).toBeNull();
    expect(movingWindowInputs('moving_avg(measure("A"), "month", literal(6)) * literal(2)')).toBeNull();
  });
});


describe("prior-period target intent", () => {
  const measures = [{ id: "m1", name: "Revenue" }];
  const form = { ...EMPTY_FORM, kpi_type: "growth_rate" as const, primaryMeasure: "m1",
    expression: 'pct_change(measure("Revenue"), "quarter")', target_type: "prior_period" as const,
    target_period: "quarter" };

  it("derives an implicit target from the complete KPI expression", () => {
    expect(buildTargetExpression(form, measures)).toBe('prior_period(pct_change(measure("Revenue"), "quarter"), "quarter")');
  });
  it("retains an explicitly saved target independently of the value input", () => {
    const target = 'prior_period(measure("Budget"), "year")';
    expect(buildTargetExpression({ ...form, target_expression: target }, measures)).toBe(target);
  });
});
