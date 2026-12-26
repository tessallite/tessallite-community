/**
 * Phase 4.3 — Drill-through payload + hierarchy path tests.
 *
 * Tests the drill-through data flow: grouping level construction,
 * hierarchy path accumulation, and drill request shape.
 */
import { describe, it, expect } from "vitest";
import type {
  Dimension,
  DrillableHierarchy,
  DrillThroughFilter,
  DrillThroughRequest,
  DrillThroughResponse,
  HierarchyPathEntry,
} from "../../../api/types";
import { buildDrillInvocation, buildInitialGroupingLevels, buildSlicerFilters } from "./drillRequest";
import type { PivotColumnMeasure } from "./measureColumns";

function dim(name: string, overrides: Partial<Dimension> = {}): Dimension {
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
    ...overrides,
  };
}

function accumulateDrillLevel(
  existing: DrillThroughFilter[],
  pathEntry: HierarchyPathEntry,
): DrillThroughFilter[] {
  return [
    ...existing,
    { column: pathEntry.dimension_name, op: "eq" as const, value: pathEntry.value },
  ];
}

describe("buildInitialGroupingLevels", () => {
  it("builds equality filters for row and col dimensions", () => {
    const levels = buildInitialGroupingLevels(
      { rowKey: [], colKey: [], rowValues: ["US", 2025], colValues: ["Electronics"], measureValue: 1 },
      [dim("country"), dim("year")],
      [dim("category")],
    );
    expect(levels).toEqual([
      { column: "country", op: "eq", value: "US" },
      { column: "year", op: "eq", value: 2025 },
      { column: "category", op: "eq", value: "Electronics" },
    ]);
  });

  /** Bug-19290. The router reads a numeric member only in plain decimals. */
  it("writes scientific numeric members in plain decimals and leaves every other member as read", () => {
    const members: Array<[string, unknown, unknown]> = [
      ["numeric(12,7)", "1E-7", "0.0000001"], ["float8", 1e-7, "0.0000001"], ["float8", -2.5e-5, "-0.000025"],
      ["bignumeric", "1.5E+3", 1500], ["float8", 0.5, 0.5], ["numeric", "0042.10", "0042.10"], ["numeric", null, null],
      ["numeric", 0, 0], ["text", "1E-7", "1E-7"], ["date", "2024-01-31", "2024-01-31"],
    ];
    const levels = buildInitialGroupingLevels(
      { rowKey: [], colKey: [], rowValues: members.map(([, value]) => value), colValues: [], measureValue: 1 },
      members.map(([data_type], i) => dim(`d${i}`, { data_type })), [],
    );
    expect(levels.map(level => level.value)).toEqual(members.map(([, , sent]) => sent));
  });

  it("handles empty dims", () => {
    const levels = buildInitialGroupingLevels(
      { rowKey: [], colKey: [], rowValues: [], colValues: [], measureValue: 1 },
      [],
      [],
    );
    expect(levels).toEqual([]);
  });

  it("handles null values from pivot cell", () => {
    const levels = buildInitialGroupingLevels(
      { rowKey: [], colKey: [], rowValues: [null], colValues: [], measureValue: 1 },
      [dim("region")],
      [],
    );
    expect(levels).toEqual([{ column: "region", op: "eq", value: null }]);
  });
});

describe("hierarchy drill path accumulation", () => {
  it("accumulates levels as user drills deeper", () => {
    const initial = buildInitialGroupingLevels(
      { rowKey: [], colKey: [], rowValues: [2025], colValues: [], measureValue: 1 },
      [dim("year")],
      [],
    );

    const afterMonth = accumulateDrillLevel(initial, {
      level_name: "Month",
      dimension_name: "month",
      value: "2025-03",
    });

    expect(afterMonth).toEqual([
      { column: "year", op: "eq", value: 2025 },
      { column: "month", op: "eq", value: "2025-03" },
    ]);

    const afterDay = accumulateDrillLevel(afterMonth, {
      level_name: "Day",
      dimension_name: "day",
      value: "2025-03-15",
    });

    expect(afterDay).toEqual([
      { column: "year", op: "eq", value: 2025 },
      { column: "month", op: "eq", value: "2025-03" },
      { column: "day", op: "eq", value: "2025-03-15" },
    ]);
  });

  it("does not mutate original array", () => {
    const initial = [{ column: "year", op: "eq" as const, value: 2025 }];
    const copy = [...initial];
    accumulateDrillLevel(initial, {
      level_name: "M",
      dimension_name: "month",
      value: 3,
    });
    expect(initial).toEqual(copy);
  });
});

describe("drill request shape", () => {
  it("includes hierarchy_id when drilling a hierarchy", () => {
    const request: DrillThroughRequest = {
      grouping_levels: [{ column: "year", op: "eq", value: 2025 }],
      limit: 50,
      hierarchy_id: "h-1234",
    };
    expect(request.hierarchy_id).toBe("h-1234");
    expect(request.grouping_levels).toHaveLength(1);
  });

  it("omits hierarchy_id for leaf drill", () => {
    const request: DrillThroughRequest = {
      grouping_levels: [{ column: "day", op: "eq", value: "2025-03-15" }],
      limit: 50,
    };
    expect(request.hierarchy_id).toBeUndefined();
  });

  it("can request force-live source routing for drill-through", () => {
    const request: DrillThroughRequest = {
      grouping_levels: [{ column: "country", op: "eq", value: "US" }],
      limit: 50,
      force_route: "source",
    };
    expect(request.force_route).toBe("source");
  });

});

describe("total-cell REST invocation contract (Bug-8047)", () => {
  const rowDims = [dim("region"), dim("city")];
  const colDims = [dim("year"), dim("month")];
  const selectedMeasure = {
    id: "synthetic-revenue-avg",
    name: "revenue__avg__0",
    display_name: "Revenue (Average)",
    measure_type: "standard",
    default_agg: "SUM",
    _measureId: "measure-revenue",
    _alias: "revenue__avg__0",
    _agg: "AVG",
    _baseName: "revenue",
  } as PivotColumnMeasure;

  it.each([["", "AS_DEFINED"], ["SUM", "SUM"]])(
    "drills the balance column selected with aggregation %j",
    (selection, expected) => {
      const { request } = buildDrillInvocation({
        measure: { ...selectedMeasure, semi_additive_behavior: "last_non_empty", _agg: selection },
        groupingLevels: [{ column: "region", op: "eq", value: "North" }],
        filters: [],
        hierarchyId: "geography",
        limit: 50,
      });
      expect(request.override_agg).toBe(expected);
      expect(request.hierarchy_id).toBe("geography");
      expect(request.detail_rows).toBeUndefined();
    },
  );
  const dimensionsById = new Map([
    ["status-id", dim("status")],
    ["date-id", dim("order_date")],
  ]);
  const filters = buildSlicerFilters(
    [
      { dimensionId: "status-id", op: "in", values: ["Open", "Closed"] },
      { dimensionId: "date-id", op: "between", values: ["2026-01-01", "2026-01-31"] },
    ],
    dimensionsById,
  );
  if (!filters) throw new Error("Expected supported filters");
  const cases: Array<[string, unknown[], unknown[], DrillThroughFilter[]]> = [
    ["row subtotal", ["North"], [2024, "Jan"], [
      { column: "region", op: "eq", value: "North" },
      { column: "year", op: "eq", value: 2024 },
      { column: "month", op: "eq", value: "Jan" },
    ]],
    ["column subtotal", ["North", "Boston"], [2024], [
      { column: "region", op: "eq", value: "North" },
      { column: "city", op: "eq", value: "Boston" },
      { column: "year", op: "eq", value: 2024 },
    ]],
    ["cross subtotal", ["North"], [2024], [
      { column: "region", op: "eq", value: "North" },
      { column: "year", op: "eq", value: 2024 },
    ]],
    ["row grand total", ["North", "Boston"], [], [
      { column: "region", op: "eq", value: "North" },
      { column: "city", op: "eq", value: "Boston" },
    ]],
    ["column grand total", [], [2024, "Jan"], [
      { column: "year", op: "eq", value: 2024 },
      { column: "month", op: "eq", value: "Jan" },
    ]],
    ["grand-grand total", [], [], []],
  ];

  it.each(cases)("builds the exact %s invocation", (_label, rowValues, colValues, groupingLevels) => {
    const coord = {
      rowKey: rowValues.map(String),
      colKey: colValues.map(String),
      rowValues,
      colValues,
      measureValue: 100,
    };
    const invocation = buildDrillInvocation({
      measure: selectedMeasure,
      groupingLevels: buildInitialGroupingLevels(coord, rowDims, colDims),
      filters,
      limit: 50,
    });
    expect(invocation).toEqual({
      measureId: "measure-revenue",
      request: {
        grouping_levels: groupingLevels,
        detail_rows: true,
        filters: [
          { column: "status", op: "in", value: ["Open", "Closed"] },
          { column: "order_date", op: "between", value: ["2026-01-01", "2026-01-31"] },
        ],
        limit: 50,
        override_agg: "AVG",
      },
    });
  });

  it("forwards an explicit override even when it matches the model's default function", () => {
    const invoke = (agg: string) => buildDrillInvocation({
      measure: { ...selectedMeasure, _agg: agg, default_agg: "sum" },
      groupingLevels: [],
      filters: [],
      limit: 50,
    }).request;
    expect(invoke("SUM").override_agg).toBe("SUM");
    expect(invoke("")).not.toHaveProperty("override_agg");
  });
});

describe("drill response hierarchy metadata", () => {
  it("hierarchy mode includes drill_dimension and drillable_hierarchies", () => {
    const response: DrillThroughResponse = {
      columns: ["month", "amount"],
      rows: [{ month: "2025-01", amount: 100 }],
      page: { cursor: "c0", next_cursor: null, has_more: false },
      drill_mode: "hierarchy",
      drill_dimension: {
        id: "dim-month",
        name: "month",
        display_name: "Month",
      },
      hierarchy_path: [
        { level_name: "Year", dimension_name: "year", value: 2025 },
      ],
      drillable_hierarchies: [
        {
          hierarchy_id: "h-date",
          hierarchy_name: "Date",
          current_level_name: "Month",
          next_level_name: "Day",
        },
      ],
      route_type: "source",
      execution_ms: 5,
      bytes_processed: 0,
      rows_returned: 1,
    };

    expect(response.drill_mode).toBe("hierarchy");
    expect(response.drill_dimension?.name).toBe("month");
    expect(response.hierarchy_path).toHaveLength(1);
    expect(response.drillable_hierarchies).toHaveLength(1);
  });

  it("leaf mode has no drill_dimension", () => {
    const response: DrillThroughResponse = {
      columns: ["day", "amount"],
      rows: [],
      page: { cursor: "c0", next_cursor: null, has_more: false },
      drill_mode: "leaf",
      drill_dimension: null,
      hierarchy_path: [
        { level_name: "Year", dimension_name: "year", value: 2025 },
        { level_name: "Month", dimension_name: "month", value: "2025-03" },
      ],
      drillable_hierarchies: [],
      route_type: "source",
      execution_ms: 3,
      bytes_processed: 0,
      rows_returned: 0,
    };

    expect(response.drill_mode).toBe("leaf");
    expect(response.drill_dimension).toBeNull();
    expect(response.drillable_hierarchies).toHaveLength(0);
  });
});

describe("hierarchy picker logic", () => {
  it("multiple hierarchies require user selection", () => {
    const options: DrillableHierarchy[] = [
      {
        hierarchy_id: "h-date",
        hierarchy_name: "Date",
        current_level_name: "Year",
        next_level_name: "Month",
      },
      {
        hierarchy_id: "h-geo",
        hierarchy_name: "Geography",
        current_level_name: "Country",
        next_level_name: "City",
      },
    ];
    expect(options.length > 1).toBe(true);
    const selected = options.find((h) => h.hierarchy_id === "h-geo");
    expect(selected?.hierarchy_name).toBe("Geography");
  });

  it("single hierarchy auto-selects", () => {
    const options: DrillableHierarchy[] = [
      {
        hierarchy_id: "h-date",
        hierarchy_name: "Date",
        current_level_name: "Year",
        next_level_name: "Month",
      },
    ];
    expect(options.length).toBe(1);
    const auto = options[0];
    expect(auto.hierarchy_id).toBe("h-date");
  });
});

describe("slicer filters forwarded to drill (Bug-12118)", () => {
  it("keeps empty text in equality and member lists while omitting unset filters", () => {
    const filters = buildSlicerFilters(
      [
        { dimensionId: "region-id", op: "eq", values: [""] },
        { dimensionId: "city-id", op: "in", values: ["", "(blank)", "Paris"] },
        { dimensionId: "city-id", op: "in", values: [] },
        { dimensionId: "city-id", op: "gt", values: [""] },
      ],
      new Map([["region-id", dim("region")], ["city-id", dim("city")]]),
    );
    expect(filters).toEqual([
      { column: "region", op: "eq", value: "" },
      { column: "city", op: "in", value: ["", "(blank)", "Paris"] },
    ]);
  });
});

it("drills with the pivot's whole-day timestamp range and typed slicer values", () => {
  const dimensionsById = new Map([
    ["ts", dim("ordered_at", { is_time_dim: true, data_type: "TIMESTAMP" })],
    ["flag", dim("flag", { data_type: "boolean" })],
    ["year", dim("year", { data_type: "integer" })],
    ["key", dim("account_key", { data_type: "bigint" })],
  ]);
  expect(buildSlicerFilters([
    { dimensionId: "ts", op: "between", values: ["2024-01-01", "2024-01-31"] },
    { dimensionId: "ts", op: "lte", values: ["2024-12-31"] },
    { dimensionId: "flag", op: "eq", values: ["false"] },
    { dimensionId: "year", op: "in", values: ["2024", "2025"] },
    { dimensionId: "key", op: "eq", values: ["9007199254740993"] },
  ], dimensionsById)).toEqual([
    { column: "ordered_at", op: "gte", value: "2024-01-01" },
    { column: "ordered_at", op: "lt", value: "2024-02-01" },
    { column: "ordered_at", op: "lt", value: "2025-01-01" },
    { column: "flag", op: "eq", value: false },
    { column: "year", op: "in", value: [2024, 2025] },
    // Beyond a double's exact range the number travels as its exact text.
    { column: "account_key", op: "eq", value: "9007199254740993" },
  ]);
  // "Not equal to a day" needs an OR, which drill filters cannot carry.
  expect(buildSlicerFilters([
    { dimensionId: "year", op: "eq", values: ["2024"] },
    { dimensionId: "ts", op: "ne", values: ["2024-01-31"] },
  ], dimensionsById)).toBeNull();
  // Nor can it carry a saved list of several days; a list of one is that day.
  expect(buildSlicerFilters([
    { dimensionId: "ts", op: "in", values: ["2024-01-01", "2024-01-31"] },
  ], dimensionsById)).toBeNull();
  expect(buildSlicerFilters([{ dimensionId: "ts", op: "in", values: ["2024-01-31"] }], dimensionsById)).toEqual([
    { column: "ordered_at", op: "gte", value: "2024-01-31" },
    { column: "ordered_at", op: "lt", value: "2024-02-01" },
  ]);
  expect(buildSlicerFilters([
    { dimensionId: "ts", op: "ne", values: ["2024-01-31 10:00:00"] },
    { dimensionId: "year", op: "ne", values: ["2024"] },
  ], dimensionsById)).toEqual([
    { column: "ordered_at", op: "neq", value: "2024-01-31 10:00:00" },
    { column: "year", op: "neq", value: 2024 },
  ]);
});

it("drills a mixed timestamp range with the pivot's bounds and sends equal numbers as equal JSON", () => {
  const dimensionsById = new Map([
    ["ts", dim("ordered_at", { is_time_dim: true, data_type: "timestamp" })],
    ["amount", dim("amount", { data_type: "numeric(20,2)" })],
    ["account", dim("account", { data_type: "bigint" })],
    ["units", dim("units", { data_type: "integer" })],
    ["code", dim("code", { data_type: "text" })],
  ]);
  const range = buildSlicerFilters(
    [{ dimensionId: "ts", op: "between", values: ["2024-01-01 12:00:00", "2024-01-31"] }],
    dimensionsById,
  );
  expect(range).toEqual([
    { column: "ordered_at", op: "gte", value: "2024-01-01 12:00:00" },
    { column: "ordered_at", op: "lt", value: "2024-02-01" },
  ]);
  const rows = ["2024-01-01 11:59:00", "2024-01-01 12:00:00", "2024-01-31 00:00:00",
    "2024-01-31 18:00:00", "2024-02-01 00:00:00"];
  const inRange = (at: string) => range?.every(filter =>
    filter.op === "gte" ? at >= String(filter.value) : at < String(filter.value));
  expect(rows.filter(inRange)).toEqual(["2024-01-01 12:00:00", "2024-01-31 00:00:00", "2024-01-31 18:00:00"]);

  const sent = (text: string, dimensionId = "amount") => buildSlicerFilters(
    [{ dimensionId, op: "eq", values: [text] }], dimensionsById)?.[0].value;
  expect(["0042", "42", "00.50", "0.50"].map(value => sent(value))).toEqual([42, 42, 0.5, 0.5]);
  expect(["0042", "42"].map(value => sent(value, "code"))).toEqual(["0042", "42"]);
  expect(sent("0012345678901234567.25")).toBe("12345678901234567.25");
  for (const member of ["0.0000001", "1E-7", String(0.0000001)]) {
    expect(sent(member)).toBe("0.0000001");
  }
  for (const suffix of ["", ".0", ".000"]) {
    expect(sent("9007199254740993" + suffix, "account")).toBe("9007199254740993");
  }
  expect(buildSlicerFilters([
    { dimensionId: "units", op: "gt", values: ["1E-5"] },
    { dimensionId: "units", op: "lt", values: ["-.00001"] },
    { dimensionId: "account", op: "between", values: ["-9007199254740993.01", "9007199254740993.99"] },
  ], dimensionsById)).toEqual([
    { column: "units", op: "gte", value: 1 },
    { column: "units", op: "lte", value: -1 },
    { column: "account", op: "between", value: ["-9007199254740993", "9007199254740993"] },
  ]);
  expect(sent("1E-7", "code")).toBe("1E-7");
  expect(sent("1.234567890123456789E-7")).toBe("0.0000001234567890123456789");
  expect(() => sent("1e-9007199254740991")).toThrow(RangeError);
  expect(sent("0.00001")).toBe("0.00001");
  expect(sent("0.0001")).toBe(0.0001);
  expect(sent("1000000000000000000000")).toBe("1000000000000000000000");
  const filters = buildSlicerFilters([
    { dimensionId: "amount", op: "gt", values: ["-1E-7"] },
    { dimensionId: "amount", op: "in", values: ["1E-5", "0.5", "12345678901234567.25"] },
    { dimensionId: "amount", op: "between", values: ["1e-7", "0.5"] },
  ], dimensionsById);
  expect(filters?.map(filter => filter.value)).toEqual([
    "-0.0000001", ["0.00001", 0.5, "12345678901234567.25"], ["0.0000001", 0.5],
  ]);
  expect(sent("12.50")).toBe(12.5);
  expect(sent("12.5")).toBe(12.5);
  expect(sent("1e3")).toBe(1000);
  expect(sent("1000")).toBe(1000);
  // A value a double cannot hold exactly keeps its exact text.
  expect(sent("12345678901234567.25")).toBe("12345678901234567.25");
});
