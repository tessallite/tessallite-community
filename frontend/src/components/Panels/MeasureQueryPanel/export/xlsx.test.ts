import ExcelJS from "exceljs";
import { Readable } from "node:stream";
import { describe, it, expect } from "vitest";
import type { Dimension, ExecuteResponse, Measure } from "../../../../api/types";
import { assembleServerTotals } from "../subtotalRequery";
import { buildColumnMeasures } from "../measureColumns";
import { computePivot } from "../pivot";
import { computeTotals } from "../totals";
import { pivotToXlsx } from "./xlsx";
import { pivotToCsv } from "./csv";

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

function measure(name: string, overrides: Partial<Measure> = {}): Measure {
  return {
    id: name,
    name,
    display_name: name,
    source_column_id: null,
    source_column_name: null,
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
  };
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

async function blobToArrayBuffer(blob: Blob): Promise<ArrayBuffer> {
  if (typeof blob.arrayBuffer === "function") {
    return blob.arrayBuffer();
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(blob);
  });
}

async function readRows(blob: Blob): Promise<unknown[][]> {
  const workbook = new ExcelJS.Workbook();
  await workbook.xlsx.load(await blobToArrayBuffer(blob));
  const worksheet = workbook.getWorksheet("Pivot");
  expect(worksheet).toBeDefined();
  const rows: unknown[][] = [];
  worksheet!.eachRow((row) => {
    rows.push(row.values as unknown[]);
  });
  return rows;
}

async function readWorkbook(blob: Blob): Promise<ExcelJS.Workbook> {
  const workbook = new ExcelJS.Workbook();
  await workbook.xlsx.load(await blobToArrayBuffer(blob));
  return workbook;
}

describe("pivotToXlsx percent value integrity (F-015-01)", () => {
  it("writes the RAW ratio and delegates x100 to the native Excel percent format", async () => {
    const pctMeasure = measure("Margin", { format: "percent" as never });
    const pivot = computePivot(
      exec([
        { region: "APAC", Margin: 0.25 },   // displays 25%
        { region: "EMEA", Margin: 1.5 },    // displays 150%
        { region: "NA", Margin: 0.008 },    // displays ~1%
      ]),
      pctMeasure,
      [dim("region")],
      [],
    );

    const blob = await pivotToXlsx(pivot, pctMeasure);
    const workbook = await readWorkbook(blob);
    const ws = workbook.getWorksheet("Pivot")!;
    const rows: (string | number | null)[][] = [];
    ws.eachRow((row) => rows.push(row.values as (string | number | null)[]));

    // Row 0 is the header; data starts at index 1.
    const apac = rows.find((r) => r[1] === "APAC")!;
    const emea = rows.find((r) => r[1] === "EMEA")!;
    const na = rows.find((r) => r[1] === "NA")!;

    // The stored cell VALUE is the untouched engine ratio — never pre-scaled.
    // A user who sums/charts/re-imports the column reads the real number, not a
    // 100x-inflated one. Excel's `0%` format renders it as "25%" for display.
    expect(apac[2]).toBeCloseTo(0.25, 10);
    expect(emea[2]).toBeCloseTo(1.5, 10);
    expect(na[2]).toBeCloseTo(0.008, 10);

    // The DISPLAY scaling lives in the native percent number format.
    const dataCell = ws.getCell(
      rows.findIndex((r) => r[1] === "APAC") + 1,
      2,
    );
    expect(dataCell.numFmt).toBe("0%");
  });

  it("removes the percent format only from the raw selection and its total", async () => {
    const selections = [{ measureId: "Rate", agg: "SUM" }, { measureId: "Rate", agg: "SUM" }];
    const [raw, percent] = buildColumnMeasures(selections, [measure("Rate", { format: "percent" })],
      key => key, undefined, new Map([[selections[0], null]]));
    const pivot = computePivot(exec([{ region: "A", [raw.name]: 0.001234, [percent.name]: 0.001234 }]),
      raw, [dim("region")], [], [percent]);
    const sheet = (await readWorkbook(await pivotToXlsx(pivot, raw, {
      extraMeasures: [percent], showGrandTotals: true,
      allTotals: new Map([raw, percent].map(m => [m.name, computeTotals(pivot, m)])),
    }))).getWorksheet("Pivot")!;
    for (const row of [2, 3]) {
      expect(sheet.getCell(row, 2).value).toBe(0.001234);
      expect(sheet.getCell(row, 2).numFmt ?? "General").toBe("General");
      expect(sheet.getCell(row, 3).value).toBe(0.001234);
      expect(sheet.getCell(row, 3).numFmt).toBe("0%");
    }
  });

  it("shows a measure without a format as its raw value, chosen explicitly or not", async () => {
    const selections = [{ measureId: "Rate", agg: "SUM" }, { measureId: "Rate", agg: "SUM" }];
    const [unset, none] = buildColumnMeasures(selections, [measure("Rate")],
      key => key, undefined, new Map([[selections[1], null]]));
    const pivot = computePivot(exec([{ region: "A", [unset.name]: 0.001234, [none.name]: 0.001234 }]),
      unset, [dim("region")], [], [none]);
    const sheet = (await readWorkbook(await pivotToXlsx(pivot, unset, {
      extraMeasures: [none], showGrandTotals: true,
      allTotals: new Map([unset, none].map(m => [m.name, computeTotals(pivot, m)])),
    }))).getWorksheet("Pivot")!;
    for (const cell of [[2, 2], [2, 3], [3, 2], [3, 3]].map(([row, col]) => sheet.getCell(row, col))) {
      expect(cell.value).toBe(0.001234);
      expect(cell.numFmt ?? "General").toBe("General");
    }
  });

  it("percent_2dp keeps the raw ratio with a 0.00% display format", async () => {
    const pctMeasure = measure("Rate", { format: "percent_2dp" as never });
    const pivot = computePivot(
      exec([{ region: "X", Rate: 1.01 }]),
      pctMeasure,
      [dim("region")],
      [],
    );
    const blob = await pivotToXlsx(pivot, pctMeasure);
    const ws = (await readWorkbook(blob)).getWorksheet("Pivot")!;
    const dataRow = (ws.getRow(2).values as (string | number | null)[]);
    expect(dataRow[2]).toBeCloseTo(1.01, 10); // raw, not 101
    expect(ws.getCell(2, 2).numFmt).toBe("0.00%");
  });

  it("exports a custom format as worksheet presentation and keeps the numeric cell", async () => {
    const format = '0,,.0"M";(0,,.0"M")';
    const revenue = measure("Revenue", {
      format,
      format_presentation: { sections: [], excel_pattern: format },
    });
    const pivot = computePivot(exec([{ region: "X", Revenue: -1234500 }]), revenue, [dim("region")], []);
    const workbook = await readWorkbook(await pivotToXlsx(pivot, revenue));
    const cell = workbook.getWorksheet("Pivot")!.getCell(2, 2);
    expect(cell.value).toBe(-1234500);
    expect(cell.numFmt).toBe(format);
  });
});

describe("pivotToXlsx totals", () => {
  const rev = measure("Revenue");

  it("exports NUMERIC values and exact-decimal totals as numeric cells when precision fits", async () => {
    const pivot = computePivot(exec([
      { region: "A", Revenue: "2.5000000000000000" },
      { region: "B", Revenue: "1.000000000000000000" },
    ]), rev, [dim("region")], []);
    const totals = computeTotals(pivot, rev);
    const rows = await readRows(await pivotToXlsx(pivot, rev, {
      allTotals: new Map([[rev.name, totals]]),
      showGrandTotals: true,
    }));
    expect(rows.find((row) => row[1] === "A")?.[2]).toBe(2.5);
    expect(rows.find((row) => row[1] === "B")?.[2]).toBe(1);
    expect(rows.find((row) => row[1] === "Grand Total")?.[2]).toBe(3.5);
  });

  it.each([
    "1.00000000000000000e-400",
    "1e-320",
    "1e308",
    "1e400",
  ])("keeps %s as exact text in both the data cell and total", async (value) => {
    const pivot = computePivot(exec([{ region: "A", Revenue: value }]), rev, [dim("region")], []);
    const totals = computeTotals(pivot, rev);
    const rows = await readRows(await pivotToXlsx(pivot, rev, {
      allTotals: new Map([[rev.name, totals]]),
      showGrandTotals: true,
    }));
    expect(rows.find((row) => row[1] === "A")?.[2]).toBe(value);
    expect(typeof totals.grandGrand).toBe("string");
    expect(rows.find((row) => row[1] === "Grand Total")?.[2]).toBe(totals.grandGrand);
  });

  it("keeps exact NUMERIC text in worksheet cells when Excel numbers would round it", async () => {
    const pivot = computePivot(exec([{ region: "A", Revenue: "9007199254740993" }]), rev, [dim("region")], []);
    const totals = computeTotals(pivot, rev);
    const rows = await readRows(await pivotToXlsx(pivot, rev, {
      allTotals: new Map([[rev.name, totals]]),
      showGrandTotals: true,
    }));
    expect(rows.find((row) => row[1] === "A")?.[2]).toBe("9007199254740993");
    expect(rows.find((row) => row[1] === "Grand Total")?.[2]).toBe("9007199254740993");
  });

  it("aligns column subtotals and grand totals after a header-click sort", async () => {
    const pivot = computePivot(
      exec([
        { region: "APAC", channel: "Online", quarter: "Q1", Revenue: 30 },
        { region: "APAC", channel: "Online", quarter: "Q2", Revenue: 50 },
        { region: "EMEA", channel: "Online", quarter: "Q1", Revenue: 40 },
        { region: "EMEA", channel: "Online", quarter: "Q2", Revenue: 60 },
      ]),
      rev,
      [dim("region")],
      [dim("channel"), dim("quarter")],
    );
    const totals = computeTotals(pivot, rev);
    const blob = await pivotToXlsx(pivot, rev, {
      rowKeyOrder: [["EMEA"], ["APAC"]],
      allTotals: new Map([[rev.name, totals]]),
      showSubtotals: true,
      showGrandTotals: true,
    });

    const rows = await readRows(blob);
    const emea = rows.find((row) => row[1] === "EMEA")!;
    const apac = rows.find((row) => row[1] === "APAC")!;
    expect(emea.slice(-2)).toEqual([100, 100]);
    expect(apac.slice(-2)).toEqual([80, 80]);
  });

  it("writes localized worksheet, subtotal, and grand-total labels with the exported values", async () => {
    const pivot = computePivot(
      exec([
        { region: "APAC", channel: "Online", quarter: "Q1", Revenue: 30 },
        { region: "APAC", channel: "Online", quarter: "Q2", Revenue: 50 },
        { region: "EMEA", channel: "Online", quarter: "Q1", Revenue: 40 },
        { region: "EMEA", channel: "Online", quarter: "Q2", Revenue: 60 },
      ]),
      rev,
      [dim("region"), dim("channel")],
      [dim("quarter")],
    );
    const totals = computeTotals(pivot, rev);
    const blob = await pivotToXlsx(pivot, rev, {
      rowKeyOrder: [
        ["EMEA", "Online"],
        ["APAC", "Online"],
      ],
      allTotals: new Map([[rev.name, totals]]),
      showSubtotals: true,
      showGrandTotals: true,
      labels: {
        worksheetName: "Pivot-fr",
        subtotalSuffix: "Total-fr",
        grandTotal: "Grand-fr",
        browserTotals: "summed-fr",
      },
    });

    const workbook = await readWorkbook(blob);
    const worksheet = workbook.getWorksheet("Pivot-fr");
    expect(worksheet).toBeDefined();
    const rows: unknown[][] = [];
    worksheet!.eachRow((row) => rows.push(row.values as unknown[]));

    // One measure across column members has no measure heading: its browser-added
    // totals are named on the total headings.
    expect(rows[0]).toEqual([, "region", "channel", "Q1", "Q2", "Grand-fr [summed-fr]"]);
    expect(rows.find((row) => row[1] === "EMEA")).toEqual([
      ,
      "EMEA",
      "Online",
      40,
      60,
      100,
    ]);
    expect(rows.find((row) => row[1] === "EMEA Total-fr [summed-fr]")).toEqual([
      ,
      "EMEA Total-fr [summed-fr]",
      "",
      40,
      60,
      100,
    ]);
    expect(rows.find((row) => row[1] === "Grand-fr [summed-fr]")).toEqual([
      ,
      "Grand-fr [summed-fr]",
      "",
      70,
      110,
      180,
    ]);
  });
});

// Bug-7286: ExcelJS writes a string cell beginning with "=" as a LIVE formula.
// Dimension members are source-derived, so a planted value like `=WEBSERVICE(...)`
// would execute when the workbook is opened. The export must guard every string
// cell with a leading apostrophe while keeping genuine numbers numeric.
describe("pivotToXlsx formula-injection guard (Bug-7286)", () => {
  it("neutralises formula-leading row and column dimension members", async () => {
    const rev = measure("Revenue");
    const pivot = computePivot(
      exec([
        { region: "=cmd|'/C calc'!A0", channel: "+evil", Revenue: 100 },
        { region: "@SUM(1,1)", channel: "-danger", Revenue: 80 },
      ]),
      rev,
      [dim("region")],
      [dim("channel")],
    );
    const blob = await pivotToXlsx(pivot, rev);
    const workbook = await readWorkbook(blob);
    const ws = workbook.getWorksheet("Pivot")!;

    let sawGuardedRowMember = false;
    let sawGuardedColHeader = false;
    ws.eachRow((row) => {
      (row.values as unknown[]).forEach((v) => {
        // No cell may be an ExcelJS formula object, and no string cell may begin
        // with a bare formula trigger.
        if (v && typeof v === "object" && "formula" in (v as object)) {
          throw new Error("cell was parsed as a live formula");
        }
        if (typeof v === "string") {
          expect(["=", "+", "@"].includes(v[0])).toBe(false);
          if (v === "'=cmd|'/C calc'!A0" || v === "'@SUM(1,1)") sawGuardedRowMember = true;
          if (v === "'+evil" || v === "'-danger") sawGuardedColHeader = true;
        }
      });
    });
    expect(sawGuardedRowMember).toBe(true);
    expect(sawGuardedColHeader).toBe(true);

    // Genuine numeric measure values stay numbers, not guarded text.
    const rows: unknown[][] = [];
    ws.eachRow((row) => rows.push(row.values as unknown[]));
    const dataRow = rows.find((r) =>
      typeof r[1] === "string" && (r[1] as string).startsWith("'=cmd"),
    )!;
    expect(dataRow.some((v) => v === 100)).toBe(true);
  });
});


it("keeps text, real zero and missing measure values distinct in both exports", async () => {
  const m = measure("Latest");
  const pivot = computePivot(exec([
    { region: "A", Latest: "2024-07-31" }, { region: "B", Latest: null },
    { region: "C", Latest: 0 }, { region: "D", Latest: "pending" },
  ]), m, [dim("region")], []);
  const sheet = (await readWorkbook(await pivotToXlsx(pivot, m))).getWorksheet("Pivot")!;
  expect([2, 3, 4, 5].map(row => sheet.getCell(row, 2).value)).toEqual(["2024-07-31", null, 0, "pending"]);
  expect(pivotToCsv(pivot, m).split("\r\n").slice(1, 5)).toEqual(["A,2024-07-31", "B,", "C,0", "D,pending"]);
});

it("keeps numeric-looking text measures literal and exports counts over text as numbers", async () => {
  const code = measure("Code", { data_type: "text", default_agg: "max" });
  const [count] = buildColumnMeasures([{ measureId: code.id, agg: "COUNT" }], [code], key => key);
  const pivot = computePivot(exec(["0042", "0007", "42"].map((Code, i) => ({
    region: i, Code, [count.name]: "2",
  }))), code, [dim("region")], [], [count]);
  const rows = await readRows(await pivotToXlsx(pivot, code, { extraMeasures: [count] }));
  expect(rows.slice(1).map(row => row.slice(2))).toEqual([["0042", 2], ["0007", 2], ["42", 2]]);
});

it("uses the governed date type without converting identical text or rounding numeric identifiers", async () => {
  const m = measure("Revenue");
  const result = exec([{ day: "2024-01-02", code: "2024-01-02", id: 1234567890123456, exact: 1000000000000000, Revenue: 1 }]);
  result.column_types = { day: "date", code: "text" };
  const pivot = computePivot(result, m, [dim("day"), dim("code"), dim("id"), dim("exact")], []);
  const rows = await readRows(await pivotToXlsx(pivot, m));
  expect(rows[1].slice(1)).toEqual([new Date("2024-01-02"), "2024-01-02", "1234567890123456", 1000000000000000, 1]);
});

it("keeps large numeric member digits and order in CSV and Excel", async () => {
  const m = measure("Revenue");
  const response = {
    ...exec([
      { member: "9007199254740993", Revenue: 30 },
      { member: "-9007199254740993", Revenue: 10 },
      { member: "-9007199254740992", Revenue: 20 },
    ]),
    column_types: { member: "bigint" },
  };
  const pivot = computePivot(response, m, [dim("member")], []);
  const digits = ["-9007199254740993", "-9007199254740992", "9007199254740993"];
  for (const memberKeys of [false, true]) {
    const expected = memberKeys ? digits.map(key => JSON.stringify(["number", key])) : digits;
    const xlsxRows = await readRows(await pivotToXlsx(pivot, m, { memberKeys }));
    expect(xlsxRows.slice(1).map(row => row[1])).toEqual(expected);
    const csvSheet = await new ExcelJS.Workbook().csv.read(
      Readable.from([pivotToCsv(pivot, m, { memberKeys })]), { map: value => value },
    );
    expect(csvSheet.getColumn(1).values.slice(2)).toEqual(expected);
  }
});

it.each(['row', 'column'])("exports readable %s captions and native workbook types without merging members", async (axis) => {
  const date = new Date('2026-01-01T00:00:00.000Z');
  const values = [1, '1', true, 'true', date, date.toISOString(), null, '(null)', '', '(empty)', '["1"]'];
  const m = measure('Revenue');
  const pivot = computePivot(exec(values.map((value, i) => ({ member: value, Revenue: i + 1 }))),
    m, axis === 'row' ? [dim('member')] : [], axis === 'column' ? [dim('member')] : []);
  const xlsxRows = await readRows(await pivotToXlsx(pivot, m));
  const csvWorkbook = new ExcelJS.Workbook();
  const csvSheet = await csvWorkbook.csv.read(Readable.from([pivotToCsv(pivot, m)]), { map: value => value });
  const csvRows: unknown[][] = [];
  csvSheet.eachRow(row => csvRows.push(row.values as unknown[]));
  const labels = (rows: unknown[][]) => axis === 'row' ? rows.slice(1).map(row => row[1]) : rows[0].slice(1);
  const measures = (rows: unknown[][]) => axis === 'row' ? rows.slice(1).map(row => row[2]) : rows[1].slice(1);
  const members = measures(xlsxRows).map(index => values[Number(index) - 1]);
  expect(measures(csvRows).map(Number)).toEqual(measures(xlsxRows));
  expect([...measures(xlsxRows)].map(Number).sort((a, b) => a - b)).toEqual(values.map((_, i) => i + 1));
  const captions = members.map(value => value === null ? "(null)" : value === "" ? "(empty)" : value);
  expect(labels(xlsxRows)).toEqual(captions);
  expect(labels(csvRows)).toEqual(captions.map(value => value instanceof Date ? value.toISOString() : String(value)));
});

it.each(['row', 'column'])("optional keys preserve identities across filtered and combined %s exports", async axis => {
  const date = new Date('2026-01-01T00:00:00.000Z');
  const values = [1, '1', true, 'true', date, date.toISOString(), null, '(null)', '', '(empty)', '["number","1"]',
    '=North', "'=North", '@North', "'@North", '+North', "'+North", '-North', "'-North"];
  const m = measure('Revenue');
  const decode = (label: string) => label.startsWith('[') ? JSON.parse(label) : ['string', label];
  async function exportedLabels(response: ExecuteResponse, dims: Dimension[]) {
    const pivot = computePivot(response, m, axis === 'row' ? dims : [], axis === 'column' ? dims : []);
    const xlsxRows = await readRows(await pivotToXlsx(pivot, m, { memberKeys: true }));
    const workbook = new ExcelJS.Workbook();
    const csvSheet = await workbook.csv.read(Readable.from([pivotToCsv(pivot, m, { memberKeys: true })]), { map: value => value });
    const csvRows: unknown[][] = [];
    csvSheet.eachRow(row => csvRows.push(row.values as unknown[]));
    const labels = (rows: unknown[][]) => axis === 'row'
      ? rows.slice(1).flatMap(row => row.slice(1, dims.length + 1))
      : rows.slice(0, dims.length).flatMap(row => row.slice(1));
    const xlsx = labels(xlsxRows);
    // Read member labels as text; decode the explicit identity tags below.
    expect(labels(csvRows).map(String)).toEqual(xlsx.map(String));
    return xlsx.map(String);
  }
  const exportMembers = (members: unknown[]) => exportedLabels(
    exec(members.map((member, i) => ({ member, Revenue: i + 1 }))), [dim('member')]);
  const combined = await exportMembers(values);
  const singles = (await Promise.all(values.map(value => exportMembers([value])))).flat();
  expect(new Set(singles).size).toBe(values.length);
  expect(new Set(combined)).toEqual(new Set(singles));

  const response = exec([{ day: '2024-01-02', code: '2024-01-02', account: '9007199254740993',
    price: '12.50', label: '12.50', Revenue: 1 }]);
  response.column_types = { day: 'date', code: 'text', account: 'bigint', price: 'NUMERIC(8,2)', label: 'text' };
  const typed = await exportedLabels(response, ['day', 'code', 'account', 'price', 'label'].map(dim));
  expect(typed.map(decode)).toEqual([
    ['date', '2024-01-02'], ['string', '2024-01-02'], ['number', '9007199254740993'],
    ['number', '12.50'], ['string', '12.50'],
  ]);
  expect(singles.map(decode)).toEqual(values.map(value => value === null ? ['null', null] :
    [value instanceof Date ? 'date' : typeof value, String(value instanceof Date ? value.toISOString() : value)]));
});

it("names browser-added totals on the measure heading and keeps every total a formatted number", async () => {
  const revenue = measure("Revenue", { format: "currency" as never });
  const price = measure("Price", { format: "decimal_2" as never, is_additive: false });
  const pivot = computePivot(exec([
    { region: "EMEA", Revenue: 100, Price: 4 },
    { region: "APAC", Revenue: 80, Price: 6 },
  ]), revenue, [dim("region")], [], [price]);
  const routerTotals = { ...computeTotals(pivot, price), grandRow: [5], grandGrand: 5, summedInBrowser: false };
  const sheet = (await readWorkbook(await pivotToXlsx(pivot, revenue, {
    extraMeasures: [price],
    allTotals: new Map([[revenue.name, computeTotals(pivot, revenue)], [price.name, routerTotals]]),
    showGrandTotals: true,
  }))).getWorksheet("Pivot")!;
  expect(sheet.getRow(1).values).toEqual([undefined, "region", "Revenue [totals added up in browser]", "Price",
    "Revenue [totals added up in browser]", "Price"]);
  const grand = sheet.lastRow!;
  expect(grand.getCell(1).value).toBe("Grand Total");
  expect(grand.getCell(2).value).toBe(180);
  expect(grand.getCell(3).value).toBe(5);
  expect([grand.getCell(4).value, grand.getCell(5).value]).toEqual([180, 5]);
  expect(sheet.getRow(2).getCell(4).value).toBe(sheet.getRow(2).getCell(2).value);
  expect(sheet.getRow(2).getCell(4).numFmt).toBe(sheet.getRow(2).getCell(2).numFmt);
  expect(grand.getCell(2).numFmt).toBe(sheet.getRow(2).getCell(2).numFmt);
  expect(grand.getCell(3).numFmt).toBe(sheet.getRow(2).getCell(3).numFmt);
});

it("exports scalar averages and sums once without a browser totals label", async () => {
  const price = { ...measure("Price", { is_additive: false }), _agg: "AVG", _alias: "Price",
    _baseName: "Price", _measureId: "Price" };
  const amount = measure("Amount");
  const pivot = computePivot(exec([{ Price: 5, Amount: 10 }]), price, [], [], [amount]);
  const options = {
    extraMeasures: [amount],
    showGrandTotals: true,
    allTotals: new Map([
      [price.name, assembleServerTotals(pivot, price, new Map())],
      [amount.name, computeTotals(pivot, amount)],
    ]),
  };
  const sheet = (await readWorkbook(await pivotToXlsx(pivot, price, options))).getWorksheet("Pivot")!;
  expect(sheet.rowCount).toBe(2);
  expect(sheet.getRow(1).values).toEqual([undefined, "Price", "Amount"]);
  expect(sheet.getRow(2).values).toEqual([undefined, 5, 10]);
});
