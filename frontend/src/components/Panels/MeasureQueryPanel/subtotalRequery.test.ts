import { describe, it, expect } from "vitest";
import type { Dimension, ExecuteResponse, Measure, Model } from "../../../api/types";
import { computePivot, memberIdentity } from "./pivot";
import type { PivotColumnMeasure } from "./measureColumns";
import {
  needsServerSubtotals,
  grainSpecsFor,
  buildGrainSql,
  assembleServerTotals,
  isUndefinedAtGrain,
  type GrainAnswer,
  type GrainSpec,
} from "./subtotalRequery";
import { NOT_ADDITIVE, TOTAL_PENDING } from "./totals";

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
  };
}

function colMeasure(
  overrides: Partial<Measure> & Partial<PivotColumnMeasure>,
): PivotColumnMeasure {
  return {
    id: "Revenue",
    name: "Revenue__avg__0",
    display_name: "Revenue (Avg)",
    source_column_id: null,
    source_column_name: "Revenue",
    source_table_id: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    measure_type: "standard",
    expression: null,
    default_agg: "avg",
    data_type: "numeric",
    format: null,
    is_additive: false,
    redundant_partner: null,
    _alias: "Revenue__avg__0",
    _agg: "AVG",
    _baseName: "Revenue",
    _measureId: "Revenue",
    ...overrides,
  } as PivotColumnMeasure;
}

function exec(rows: Record<string, unknown>[]): ExecuteResponse {
  return {
    rows,
    columns: Object.keys(rows[0] ?? {}),
    route_type: "source",
  } as unknown as ExecuteResponse;
}

const MODEL = { slug: "modely" } as unknown as Model;

describe("needsServerSubtotals", () => {
  it("additive SUM/COUNT stay client-side", () => {
    expect(needsServerSubtotals(colMeasure({ _agg: "SUM", is_additive: true }))).toBe(false);
    expect(needsServerSubtotals(colMeasure({ _agg: "COUNT", is_additive: true }))).toBe(false);
  });
  it("non-additive aggs need server totals", () => {
    for (const agg of ["AVG", "MIN", "MAX", "COUNT_DISTINCT"]) {
      expect(needsServerSubtotals(colMeasure({ _agg: agg, is_additive: false }))).toBe(true);
    }
  });
  it("record count stays client-side", () => {
    expect(needsServerSubtotals(colMeasure({ _recordCount: true, _agg: "COUNT" }))).toBe(false);
  });
  it("scratchpad calc with expression needs server totals", () => {
    expect(
      needsServerSubtotals(
        colMeasure({ measure_type: "calculated", _scratchpad: true, expression: "a/b" }),
      ),
    ).toBe(true);
  });
});

describe("server subtotals for physical, attribute-backed and time-variant measures", () => {
  it.each([
    ["physical AVG", {}, true],
    ["user-defined attribute AVG", { user_defined_attribute_id: "uda-1" }, true],
    ["time variant with a stale additive flag", { variant_kind: "prior_year", variant_of_measure_id: "m-base", _agg: "SUM", is_additive: true }, true],
    ["additive physical SUM", { _agg: "SUM", is_additive: true }, false],
    ["additive user-defined attribute SUM", { _agg: "SUM", is_additive: true, user_defined_attribute_id: "uda-1" }, false],
  ] as const)("%s", (_name, overrides, expected) => {
    expect(
      needsServerSubtotals(colMeasure(overrides as Partial<Measure> & Partial<PivotColumnMeasure>)),
    ).toBe(expected);
  });
});

describe("grainSpecsFor", () => {
  const ids = (
    rows: string[], cols: string[], display: Parameters<typeof grainSpecsFor>[2],
  ) => grainSpecsFor(rows.map(dim), cols.map(dim), display).map((s) => s.id).sort();
  const both = { subtotals: true, grandTotals: true };

  it("asks for every grain only when two-level axes show subtotals and grand totals", () => {
    expect(ids(["region", "city"], ["year", "month"], both)).toEqual(
      ["colSub", "colSubGrand", "cross", "grandCol", "grandGrand", "grandRow", "rowSub", "rowSubGrand"].sort(),
    );
  });
  it("asks for the three grand grains when only grand totals show", () => {
    const grand = ["grandCol", "grandGrand", "grandRow"];
    expect(ids(["region", "city"], ["year", "month"], { subtotals: false, grandTotals: true })).toEqual(grand);
    // A one-level axis shows no subtotal, so turning subtotals on asks for nothing more.
    expect(ids(["region"], ["year"], both)).toEqual(grand);
  });
  it("asks for the subtotal grains alone when grand totals are hidden", () => {
    expect(ids(["region", "city"], ["year"], { subtotals: true, grandTotals: false })).toEqual(["rowSub"]);
    // Without columns a row subtotal is the subtotal over every column.
    expect(ids(["region", "city"], [], { subtotals: true, grandTotals: false })).toEqual(["rowSubGrand"]);
    expect(ids([], ["year", "month"], { subtotals: true, grandTotals: false })).toEqual(["colSubGrand"]);
  });
  it("keeps the grand-total column while rows are sorted by it", () => {
    expect(ids(["region"], ["year"], { subtotals: false, grandTotals: false, sortByGrandColumn: true }))
      .toEqual(["grandCol"]);
  });
  it("asks for nothing when no total is shown", () => {
    expect(ids(["region"], ["year"], { subtotals: false, grandTotals: false })).toEqual([]);
    expect(ids([], [], both)).toEqual([]);
  });
});

describe("buildGrainSql", () => {
  it("aggregates the measure at the grain's dims with the real aggregation", () => {
    const spec: GrainSpec = { id: "grandGrand", rowDims: [], colDims: [] };
    const sql = buildGrainSql(MODEL, [colMeasure({ _agg: "AVG" })], spec, [], []);
    expect(sql).toContain('AVG("Revenue")');
    expect(sql).toContain('FROM "modely"');
  });
  it("count_distinct renders COUNT(DISTINCT ...)", () => {
    const spec: GrainSpec = { id: "rowSubGrand", rowDims: [dim("region")], colDims: [] };
    const sql = buildGrainSql(MODEL, [colMeasure({ _agg: "COUNT_DISTINCT" })], spec, [], []);
    expect(sql).toContain('COUNT(DISTINCT "Revenue")');
    expect(sql).toContain('GROUP BY "region"');
  });
  it("answers every server-totalled measure at the grain in one query", () => {
    const spec: GrainSpec = { id: "grandCol", rowDims: [dim("region")], colDims: [] };
    const margin = colMeasure({
      measure_type: "calculated", _agg: "", _alias: "margin__as_defined__1", _baseName: "margin",
    });
    const sql = buildGrainSql(MODEL, [colMeasure({ _agg: "AVG" }), margin], spec, [], []);
    expect(sql).toContain('AVG("Revenue") AS "Revenue__avg__0"');
    expect(sql).toContain('"margin" AS "margin__as_defined__1"');
  });
});

describe("assembleServerTotals (AVG known answers)", () => {
  it("retains exact server-grain NUMERIC text", () => {
    const m = colMeasure({});
    const pivot = computePivot(exec([{ region: "A", Revenue__avg__0: "9007199254740993" }]), m, [dim("region")], []);
    const totals = assembleServerTotals(pivot, m, new Map([["grandGrand", exec([{ Revenue__avg__0: "9007199254740993" }])]]));
    expect(totals.grandGrand).toBe("9007199254740993");
    expect(totals.grandRow).toEqual(["9007199254740993"]);
  });
  it.each(["row", "column"])("uses the returned total for the empty %s-only axis (Bug-11060)", axis => {
    const measure = colMeasure({});
    const singleAxis = computePivot(exec([{ region: "permitted", Revenue__avg__0: 3 }]), measure,
      axis === "row" ? [dim("region")] : [], axis === "column" ? [dim("region")] : []);
    const results = new Map<GrainSpec["id"], ExecuteResponse>([
      ["grandGrand", exec([{ Revenue__avg__0: 2 }])],
      [axis === "row" ? "rowSubGrand" : "colSubGrand", exec([{ region: "permitted", Revenue__avg__0: 3 }])],
    ]);
    const totals = assembleServerTotals(singleAxis, measure, results);
    expect(totals.grandGrand).toBe(2);
    expect(axis === "row" ? totals.grandRow : totals.grandCol).toEqual([2]);
    const subtotals = axis === "row" ? totals.rowSubtotals : totals.colSubtotals;
    expect(subtotals.get("permitted")).toEqual([3]);
  });
  it("matches server subtotals by exact large numeric dimension key", () => {
    const measure = colMeasure({});
    const column_types = { account: "bigint" };
    const pivot = computePivot({
      ...exec([
        { account: "9007199254740993", Revenue__avg__0: 10 },
        { account: "9007199254740992", Revenue__avg__0: 4 },
      ]), column_types,
    }, measure, [dim("account")], []);
    const answers = new Map<GrainSpec["id"], ExecuteResponse>([["rowSubGrand", {
      ...exec([
        { account: "9007199254740993", Revenue__avg__0: 70 },
        { account: "9007199254740992", Revenue__avg__0: 22 },
      ]), column_types,
    }]]);
    const totals = assembleServerTotals(pivot, measure, answers);
    expect(pivot.rowKeys.map(([key]) => memberIdentity(key))).toEqual([
      { type: "number", value: "9007199254740992" },
      { type: "number", value: "9007199254740993" },
    ]);
    expect(pivot.rowKeys.map(([key]) => totals.rowSubtotalGrand.get(key))).toEqual([22, 70]);
  });
  const m = colMeasure({ _agg: "AVG" });
  const rowDims = [dim("region")];
  const colDims = [dim("year")];
  // Detail cells (each an AVG at leaf grain): EMEA/2024=100, EMEA/2025=120,
  // APAC/2024=80, APAC/2025=90.
  const pivot = computePivot(
    exec([
      { region: "EMEA", year: "2024", Revenue__avg__0: 100 },
      { region: "EMEA", year: "2025", Revenue__avg__0: 120 },
      { region: "APAC", year: "2024", Revenue__avg__0: 80 },
      { region: "APAC", year: "2025", Revenue__avg__0: 90 },
    ]),
    m,
    rowDims,
    colDims,
  );

  it("uses the re-aggregated grand total, not the sum of averages", () => {
    // Server grand-total AVG over all rows = 97.5 (NOT 100+120+80+90 = 390).
    const results = new Map<GrainSpec["id"], ExecuteResponse>();
    results.set("grandGrand", exec([{ Revenue__avg__0: 97.5 }]));
    // Row-subtotal-grand: per-region AVG (EMEA=110, APAC=85), not the row sum.
    results.set(
      "rowSubGrand",
      exec([
        { region: "EMEA", Revenue__avg__0: 110 },
        { region: "APAC", Revenue__avg__0: 85 },
      ]),
    );
    // Grand row (per year AVG across regions): 2024=90, 2025=105.
    results.set(
      "grandRow",
      exec([
        { year: "2024", Revenue__avg__0: 90 },
        { year: "2025", Revenue__avg__0: 105 },
      ]),
    );

    const totals = assembleServerTotals(pivot, m, results);
    expect(totals.grandGrand).toBe(97.5);
    // rowKeys are alpha-sorted: ["APAC"], ["EMEA"].
    expect(totals.rowSubtotalGrand.get("APAC")).toBe(85);
    expect(totals.rowSubtotalGrand.get("EMEA")).toBe(110);
    // colKeys: ["2024"], ["2025"].
    expect(totals.grandRow).toEqual([90, 105]);
  });

  it("a grain the router refuses shows unavailable; answered grains keep their value", () => {
    // A time comparison has no value at a grain whose rows span several
    // periods; the router refuses that grain only.
    const results = new Map<GrainSpec["id"], GrainAnswer>([
      ["rowSubGrand", exec([
        { region: "EMEA", Revenue__avg__0: 110 },
        { region: "APAC", Revenue__avg__0: 85 },
      ])],
      ["grandRow", NOT_ADDITIVE],
      ["grandGrand", NOT_ADDITIVE],
      ["cross", NOT_ADDITIVE],
    ]);
    const totals = assembleServerTotals(pivot, m, results);
    expect(totals.rowSubtotalGrand.get("EMEA")).toBe(110);
    expect(totals.grandRow).toEqual([NOT_ADDITIVE, NOT_ADDITIVE]);
    expect(totals.grandGrand).toBe(NOT_ADDITIVE);
    expect([...totals.crossSubtotals.values()].every((v) => v === NOT_ADDITIVE)).toBe(true);
    expect(totals.colSubtotalGrand.get("2024")).toBe(TOTAL_PENDING);
  });

  it("recognises only the router's typed no-value-at-grain refusal", () => {
    const refusal = { response: { status: 422, data: { detail: { error_type: "measure_undefined_at_grain" } } } };
    expect(isUndefinedAtGrain(refusal)).toBe(true);
    expect(isUndefinedAtGrain({ response: { status: 422, data: { detail: { error_type: "feature_not_supported" } } } })).toBe(false);
    expect(isUndefinedAtGrain(new Error("network"))).toBe(false);
  });

  it("a grain with no server row leaves the slot null, never NOT_ADDITIVE", () => {
    const results = new Map<GrainSpec["id"], ExecuteResponse>();
    results.set("rowSubGrand", exec([]));
    results.set("grandRow", exec([]));
    results.set("grandGrand", exec([{ Revenue__avg__0: 97.5 }]));
    const totals = assembleServerTotals(pivot, m, results);
    expect(totals.grandGrand).toBe(97.5);
    expect(totals.rowSubtotalGrand.get("APAC")).toBeNull();
    expect(totals.grandRow.every((v) => v === null)).toBe(true);
  });
});
