import { describe, it, expect } from "vitest";
import type { Dimension, ExecuteResponse, Measure } from "../../../api/types";
import { cellLookupKey, cellMeasureValue, computePivot } from "./pivot";
import { NOT_ADDITIVE, computeTotals, isTotalableMeasure } from "./totals";

function dim(name: string): Dimension {
  return {
    id: name,
    name,
    display_name: name,
    source_column_id: null,
    source_column_name: name,
    source_table_id: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    hierarchy: null,
    is_time_dim: false,
    time_grain: null,
    redundant_partner: null,
  } as unknown as Dimension;
}

function measure(name: string, overrides: Partial<Measure> = {}): Measure {
  return {
    id: name,
    name,
    display_name: name,
    source_column_id: null,
    source_column_name: name,
    source_table_id: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    measure_type: "standard",
    expression: null,
    default_agg: "sum",
    data_type: "numeric",
    format: null,
    is_additive: true,
    redundant_partner: null,
    ...overrides,
  } as unknown as Measure;
}

function exec(rows: Record<string, unknown>[]): ExecuteResponse {
  return {
    rows,
    columns: Object.keys(rows[0] ?? {}),
    route_type: "source",
    aggregate_id: null,
    execution_ms: 0,
    bytes_processed: 0,
    rows_returned: rows.length,
    trace: { stages: [] },
  } as unknown as ExecuteResponse;
}

describe("isTotalableMeasure — default_agg fallback (Bug-8548)", () => {
  // Bug-8548: isTotalableMeasure only gated on the pivot column's chosen `_agg`
  // override; a measure with no override but a non-summable `default_agg`
  // (AVG/MIN/MAX/COUNT_DISTINCT) fell through to `true` and got client-side
  // summed instead of the NOT_ADDITIVE marker. Mirrors
  // subtotalRequery.ts's needsServerSubtotals fallback (`_agg || default_agg`).
  it("is not totalable when default_agg is non-summable and no _agg override is set", () => {
    const m = measure("avg_measure", { default_agg: "AVG" });
    expect(isTotalableMeasure(m)).toBe(false);
  });

  it("is totalable when default_agg is SUM/COUNT and no _agg override is set", () => {
    expect(isTotalableMeasure(measure("sum_measure", { default_agg: "sum" }))).toBe(true);
    expect(isTotalableMeasure(measure("count_measure", { default_agg: "COUNT" }))).toBe(true);
  });

  it("an explicit _agg override still takes precedence over default_agg", () => {
    const summableOverride = measure("m1", { default_agg: "AVG", _agg: "SUM" } as Partial<Measure>);
    expect(isTotalableMeasure(summableOverride)).toBe(true);
    const nonSummableOverride = measure("m2", { default_agg: "SUM", _agg: "AVG" } as Partial<Measure>);
    expect(isTotalableMeasure(nonSummableOverride)).toBe(false);
  });
});

describe("computeTotals — correctness (single-pass, Bug-7278)", () => {
  // Two-level row and col keys so cross subtotals, per-head subtotals, and
  // empty intersections are all exercised.
  const rev = measure("Revenue");
  const rowDims = [dim("region"), dim("country")];
  const colDims = [dim("year"), dim("quarter")];
  const pivot = computePivot(
    exec([
      { region: "EMEA", country: "DE", year: "2024", quarter: "Q1", Revenue: 100 },
      { region: "EMEA", country: "DE", year: "2024", quarter: "Q2", Revenue: 50 },
      { region: "EMEA", country: "FR", year: "2025", quarter: "Q1", Revenue: 40 },
      { region: "APAC", country: "JP", year: "2024", quarter: "Q1", Revenue: 30 },
      { region: "APAC", country: "JP", year: "2025", quarter: "Q2", Revenue: 20 },
    ]),
    rev,
    rowDims,
    colDims,
  );

  it("keeps additional-measure NULL separate from the first measure", () => {
    const sales = measure("Sales");
    const profit = measure("Profit");
    const p = computePivot(
      exec([
        { region: "East", Sales: 100, Profit: null },
        { region: "West", Sales: 200, Profit: 5 },
      ]),
      sales,
      [dim("region")],
      [],
      [profit],
    );
    expect(computeTotals(p, sales).grandGrand).toBe(300);
    expect(computeTotals(p, profit).grandGrand).toBe(5);
    expect(cellMeasureValue(p.byKey.get(cellLookupKey(["East"], [])), "Profit", "Sales")).toBeNull();
    expect(computeTotals(computePivot(exec([{ region: "East", Sales: 100, Profit: null }]), sales, [dim("region")], [], [profit]), profit).grandGrand).toBeNull();
  });

  it("sums exact NUMERIC text without binary64 cancellation", () => {
    const amount = measure("Amount");
    const p = computePivot(
      exec([
        { region: "A", Amount: "10000000000000000" },
        { region: "B", Amount: "1" },
        { region: "C", Amount: "-10000000000000000" },
      ]), amount, [dim("region")], [],
    );
    expect(computeTotals(p, amount).grandGrand).toBe("1");
    expect(computeTotals(computePivot(exec([{ region: "A", Amount: "9007199254740993" }]), amount, [dim("region")], []), amount).grandGrand).toBe("9007199254740993");
  });

  it("distinguishes zero and legacy first-measure cells from absent additional measures", () => {
    const sales = measure("Sales");
    const p = computePivot(exec([{ region: "East", Sales: 0 }]), sales, [dim("region")], []);
    const cell = p.byKey.get(cellLookupKey(["East"], []))!;
    expect(cellMeasureValue(cell, "Sales", "Sales")).toBe(0);
    delete cell.measureValues;
    expect(cellMeasureValue(cell, "Sales", p.firstMeasureName)).toBe(0);
    expect(cellMeasureValue(cell, "Profit", p.firstMeasureName)).toBeUndefined();
    expect(computeTotals(p, sales).grandGrand).toBe(0);
    expect(computeTotals(p, measure("Profit")).grandGrand).toBeNull();
  });

  it("grand-grand equals the sum of every cell", () => {
    const totals = computeTotals(pivot, rev);
    expect(totals.grandGrand).toBe(240);
  });

  it("row-subtotal grand sums all cells under each row head", () => {
    const totals = computeTotals(pivot, rev);
    expect(totals.rowSubtotalGrand.get("EMEA")).toBe(190); // 100+50+40
    expect(totals.rowSubtotalGrand.get("APAC")).toBe(50); // 30+20
  });

  it("col-subtotal grand sums all cells under each col head", () => {
    const totals = computeTotals(pivot, rev);
    expect(totals.colSubtotalGrand.get("2024")).toBe(180); // 100+50+30
    expect(totals.colSubtotalGrand.get("2025")).toBe(60); // 40+20
  });

  it("cross subtotals bucket by (rowHead, colHead), null for empty intersections", () => {
    const totals = computeTotals(pivot, rev);
    expect(totals.crossSubtotals.get(cellLookupKey(["EMEA"], ["2024"]))).toBe(150); // 100+50
    expect(totals.crossSubtotals.get(cellLookupKey(["EMEA"], ["2025"]))).toBe(40);
    expect(totals.crossSubtotals.get(cellLookupKey(["APAC"], ["2024"]))).toBe(30);
    expect(totals.crossSubtotals.get(cellLookupKey(["APAC"], ["2025"]))).toBe(20);
    // Every rowHead×colHead pair is present even when no cell intersects.
    expect(totals.crossSubtotals.size).toBe(4);
  });

  it("cross subtotals stay distinct when member text contains separator characters", () => {
    const sep = computePivot(
      exec([
        { region: "US||East", country: "a", year: "2024", quarter: "Q1", Revenue: 7 },
        { region: "US", country: "b", year: "East||2024", quarter: "Q1", Revenue: 11 },
      ]),
      rev,
      rowDims,
      colDims,
    );
    const totals = computeTotals(sep, rev);
    expect(totals.crossSubtotals.get(cellLookupKey(["US||East"], ["2024"]))).toBe(7);
    expect(totals.crossSubtotals.get(cellLookupKey(["US"], ["East||2024"]))).toBe(11);
    expect(totals.crossSubtotals.size).toBe(4);
  });

  it("row/col subtotal arrays and grand arrays align with axis order and sum", () => {
    const totals = computeTotals(pivot, rev);
    // Grand row summed across all its col cells == grand-grand.
    const grandRowSum = totals.grandRow.reduce<number>(
      (a, v) => a + (typeof v === "number" ? v : 0),
      0,
    );
    expect(grandRowSum).toBe(240);
    // Grand col summed across all its row cells == grand-grand.
    const grandColSum = totals.grandCol.reduce<number>(
      (a, v) => a + (typeof v === "number" ? v : 0),
      0,
    );
    expect(grandColSum).toBe(240);
  });

  it("returns null (not 0) for a head bucket whose cells are all non-numeric", () => {
    const p = computePivot(
      exec([
        { region: "EMEA", country: "DE", year: "2024", quarter: "Q1", Revenue: null },
      ]),
      rev,
      rowDims,
      colDims,
    );
    const totals = computeTotals(p, rev);
    expect(totals.grandGrand).toBeNull();
    expect(totals.rowSubtotalGrand.get("EMEA")).toBeNull();
  });

  it("non-additive measure marks every total NOT_ADDITIVE", () => {
    const nonAdditive = measure("distinct_customers", { is_additive: false });
    const totals = computeTotals(pivot, nonAdditive);
    expect(totals.grandGrand).toBe(NOT_ADDITIVE);
    expect(totals.grandRow.every((v) => v === NOT_ADDITIVE)).toBe(true);
    expect(totals.grandCol.every((v) => v === NOT_ADDITIVE)).toBe(true);
    expect([...totals.crossSubtotals.values()].every((v) => v === NOT_ADDITIVE)).toBe(true);
  });

  // R1 stage-2 adversarial finding: rowSubtotalGrand / colSubtotalGrand must be
  // the sum of the DISPLAYED per-axis subtotals, not a separate raw-cell sum.
  // Summing raw cells in a different order can round differently for values that
  // straddle the float precision gap, so the grand-of-subtotals would stop
  // reconciling with the subtotal values a user sees. This pins the
  // reconciliation with the exact mixed-magnitude fixture that exposed it.
  it("grand-of-subtotals reconciles with the displayed subtotals (float assoc)", () => {
    const rev = measure("Revenue");
    const rowDims = [dim("region"), dim("country")];
    const colDims = [dim("year")];
    // One row head "H", three cols, big/small magnitudes interleaved so that
    // per-column the ±1e16 cancel and the small values survive, but a single
    // raw accumulator over all cells would drop them.
    const p = computePivot(
      exec([
        { region: "H", country: "a", year: "2024", Revenue: 1e16 },
        { region: "H", country: "b", year: "2024", Revenue: -1e16 },
        { region: "H", country: "c", year: "2024", Revenue: 0.3 },
        { region: "H", country: "d", year: "2025", Revenue: 1e16 },
        { region: "H", country: "e", year: "2025", Revenue: -1e16 },
      ]),
      rev,
      rowDims,
      colDims,
    );
    const totals = computeTotals(p, rev);
    const subtotalArray = totals.rowSubtotals.get("H")!;
    // Grand-of-subtotals must equal the plain sum of the displayed subtotal
    // values (nulls skipped), regardless of accumulation order.
    const expected = subtotalArray.reduce<number>(
      (a, v) => a + (typeof v === "number" ? v : 0),
      0,
    );
    expect(totals.rowSubtotalGrand.get("H")).toBe(expected);
    // And that reconciled value is the meaningful 0.3, not 0.
    expect(totals.rowSubtotalGrand.get("H")).toBe(0.3);
  });
});

it("computes distinct-head cross subtotals with bounded key reads per cell", () => {
  const rev = measure("Revenue");
  const size = 32;
  const rows = Array.from({ length: size * size }, (_, i) => ({
    r: `r${Math.floor(i / size)}`, c: `c${i % size}`, Revenue: 1,
  }));
  const pivot = computePivot(exec(rows), rev, [dim("r")], [dim("c")]);
  expect(pivot.rowKeys).toHaveLength(size);
  expect(pivot.colKeys).toHaveLength(size);

  // Count head reads on both axes and on cells. A scan per head pair
  // reads at least 32 row heads per cell even if it filters before lookup.
  const keys = new Set([...pivot.rowKeys, ...pivot.colKeys]);
  for (const cell of pivot.byKey.values()) {
    keys.add(cell.rowKey);
    keys.add(cell.colKey);
  }
  let reads = 0;
  for (const key of keys) {
    const head = key[0];
    Object.defineProperty(key, 0, {
      get() {
        reads++;
        return head;
      },
    });
  }

  const totals = computeTotals(pivot, rev);
  expect(totals.grandGrand).toBe(rows.length);
  expect(totals.crossSubtotals.size).toBe(rows.length);
  // Allow four reads per axis per cell for indexing and aggregation.
  expect(reads).toBeLessThanOrEqual(8 * rows.length);
});

describe("isTotalableMeasure follows derivation and additivity, not backing (Bug-10968)", () => {
  // The three measure properties are independent. Client-side totals need a
  // plain (not calculated, not composite) measure the server calls additive.
  // Reading a source column or a user-defined attribute makes no difference; a
  // time variant is excluded by the server's own additivity verdict.
  it.each([
    ["physical, standard, plain", {}, true],
    ["user-defined attribute, standard, plain", { user_defined_attribute_id: "uda-1" }, true],
    ["time variant", { variant_kind: "prior_year", variant_of_measure_id: "m-base", is_additive: false }, false],
    ["calculated", { measure_type: "calculated", is_additive: false }, false],
    ["calculated the server calls additive", { measure_type: "calculated", is_additive: true }, false],
    ["composite", { measure_type: "composite", is_additive: true }, false],
  ] as const)("%s", (_name, overrides, expected) => {
    expect(isTotalableMeasure(measure("m", overrides as Partial<Measure>))).toBe(expected);
  });
});
