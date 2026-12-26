import { describe, it, expect } from "vitest";
import { DatabaseSync } from "node:sqlite";
import type { Dimension, Measure, Model } from "../../../api/types";
import { buildPivotSql, NumericSlicerRangeError, typedSlicerValue } from "./sql";
import { buildColumnMeasures, columnAlias, type PivotColumnMeasure } from "./measureColumns";
import { buildSlicerFilters } from "./drillRequest";
import type { Slicer } from "./types";

it("executes empty, literal placeholder, null and unset member filters distinctly", () => {
  const db = new DatabaseSync(":memory:");
  const member = dim("member");
  const value = measure("amount");
  const selection = { ...value, _baseName: value.name, _alias: "total", _agg: "sum" } as PivotColumnMeasure;
  try {
    db.exec(`CREATE TABLE sales (member TEXT, amount INTEGER);
      INSERT INTO sales VALUES ('', 1), ('(blank)', 2), (NULL, 4), ('North', 8)`);
    const execute = (op: Slicer["op"], values: string[]) => {
      const sql = buildPivotSql({slug: "sales"} as Model, [selection], [], [],
        [{dimensionId: member.id, op, values}], [member]);
      return db.prepare(sql).get()?.total;
    };
    expect(execute("eq", [""])).toBe(1);
    expect(execute("ne", [""])).toBe(10);
    expect(execute("eq", ["(blank)"])).toBe(2);
    expect(execute("in", ["", "(blank)"])).toBe(3);
    expect(execute("is_null", [])).toBe(4);
    expect(execute("eq", [])).toBe(15);
  } finally {
    db.close();
  }
});

it("matches padded numeric filters as numbers while keeping text identifiers distinct", () => {
  const db = new DatabaseSync(":memory:");
  try {
    // No affinity, so SQLite cannot silently convert the operand to the column type.
    db.exec(`CREATE TABLE sales (member, amount INTEGER);
      INSERT INTO sales VALUES (42, 1), (0.5, 2), ('0042', 4), ('42', 8)`);
    const value = measure("amount");
    const selection = { ...value, _baseName: value.name, _alias: "total", _agg: "sum" } as PivotColumnMeasure;
    const sql = (text: string, type: string) => buildPivotSql({ slug: "sales" } as Model, [selection], [], [],
      [{ dimensionId: "member", op: "eq", values: [text] }], [dim("member", { data_type: type })]);
    const totals = (type: string, values: string[]) =>
      values.map(text => db.prepare(sql(text, type)).get()?.total);
    expect(totals("NUMERIC", ["0042", "42", "00.50", "0.50"])).toEqual([1, 1, 2, 2]);
    expect(totals("TEXT", ["0042", "42"])).toEqual([4, 8]);
    expect(sql("0012345678901234567.25", "NUMERIC")).toContain("= 12345678901234567.25");
  } finally {
    db.close();
  }
});

it("filters a timestamp by whole calendar days and typed fields by their type", () => {
  const db = new DatabaseSync(":memory:");
  const orderedAt = dim("ordered_at", { is_time_dim: true, data_type: "timestamp without time zone" });
  const flag = dim("flag", { data_type: "BOOLEAN" });
  const year = dim("year", { data_type: "INT64" });
  const value = measure("amount");
  const selection = { ...value, _baseName: value.name, _alias: "total", _agg: "sum" } as PivotColumnMeasure;
  try {
    db.exec(`CREATE TABLE sales (ordered_at TEXT, flag BOOLEAN, year INTEGER, amount INTEGER);
      INSERT INTO sales VALUES ('2024-01-01 00:00:00', 1, 2024, 1), ('2024-01-31 00:00:00', 0, 2024, 2),
        ('2024-01-31 15:30:00', 1, 2024, 4), ('2024-02-01 00:00:00', 1, 2025, 8)`);
    const execute = (dimension: Dimension, op: Slicer["op"], values: string[]) => {
      const sql = buildPivotSql({ slug: "sales" } as Model, [selection], [], [],
        [{ dimensionId: dimension.id, op, values }], [dimension]);
      return db.prepare(sql).get()?.total ?? null;
    };
    expect(execute(orderedAt, "between", ["2024-01-01", "2024-01-31"])).toBe(7);
    expect(execute(orderedAt, "eq", ["2024-01-31"])).toBe(6);
    expect(execute(orderedAt, "ne", ["2024-01-31"])).toBe(9);
    expect(execute(orderedAt, "in", ["2024-01-31"])).toBe(6);
    expect(execute(orderedAt, "in", ["2024-01-01", "2024-01-31"])).toBe(7);
    expect(execute(orderedAt, "lte", ["2024-01-31"])).toBe(7);
    expect(execute(orderedAt, "gt", ["2024-01-31"])).toBe(8);
    expect(execute(orderedAt, "gte", ["2024-01-31"])).toBe(14);
    expect(execute(orderedAt, "lt", ["2024-01-31"])).toBe(1);
    // A value that is not a calendar day is compared as written.
    expect(execute(orderedAt, "eq", ["2024-01-31 15:30:00"])).toBe(4);
    expect(execute(flag, "eq", ["true"])).toBe(13);
    expect(execute(flag, "in", ["false"])).toBe(2);
    expect(execute(year, "eq", ["2025"])).toBe(8);
    const rate = dim("rate", { data_type: "NUMERIC(12,7)" });
    db.exec("ALTER TABLE sales ADD COLUMN rate REAL; UPDATE sales SET rate = CASE WHEN flag THEN 1e-7 ELSE 2e-7 END");
    for (const member of ["0.0000001", "1E-7", String(0.0000001)]) {
      expect(typedSlicerValue(rate, member)).toEqual({ kind: "number", text: "0.0000001" });
      expect(execute(rate, "eq", [member])).toBe(13);
      expect(execute(rate, "gt", [member])).toBe(2);
      expect(execute(rate, "in", [member, "3e-7"])).toBe(13);
      expect(execute(rate, "between", ["+1E-8", member])).toBe(13);
    }
    expect(typedSlicerValue(rate, "1.234567890123456789E-7")).toEqual({
      kind: "number", text: "0.0000001234567890123456789",
    });
    expect(typedSlicerValue(dim("code", { data_type: "text" }), "1E-7")).toEqual({ kind: "text", text: "1E-7" });
    for (const invalid of ["1e9007199254740991", "1e-99999999999999999999"]) {
      expect(() => execute(rate, "in", ["1", invalid])).toThrow(NumericSlicerRangeError);
    }
    // Text that is not a number stays a quoted value, never SQL.
    expect(execute(year, "eq", ["2024 OR 1=1"])).toBeNull();
  } finally {
    db.close();
  }
});

it("selects the same contributing rows in the pivot and the serialized drill", () => {
  const db = new DatabaseSync(":memory:");
  const units = dim("units", { data_type: "INTEGER" });
  const account = dim("account", { data_type: "BIGINT" });
  const selection = { ...measure("amount"), _baseName: "amount", _alias: "total", _agg: "sum" } as PivotColumnMeasure;
  try {
    // Each amount identifies one record in the sum, including the null control.
    db.exec(`CREATE TABLE sales (units INTEGER, account INTEGER, rate REAL, code TEXT, amount INTEGER);
      INSERT INTO sales VALUES (-1, 9007199254740992, 2e-7, '0.0000001', 1),
        (0, 9007199254740993, 1e-7, '1E-7', 2), (1, 9007199254740994, 1e-7, 'other', 4),
        (NULL, NULL, NULL, NULL, 8)`);
    const check = (field: Dimension, op: Slicer["op"], values: string[], expected: number | null) => {
      const slicers = [{ dimensionId: field.id, op, values }];
      const sql = buildPivotSql({ slug: "sales" } as Model, [selection], [], [], slicers, [field]);
      expect(db.prepare(sql).get()?.total).toBe(expected);
      const filters = buildSlicerFilters(slicers, new Map([[field.id, field]]));
      expect(filters).toHaveLength(1);
      const [filter] = JSON.parse(JSON.stringify(filters));
      const args = [filter.value].flat().filter(v => v !== undefined);
      if (field === units || field === account) {
        for (const arg of args) expect(String(arg)).toMatch(/^-?\d+$/);
      }
      const operators: Record<string, string> = {
        eq: "= ?", neq: "<> ?", gt: "> ?", gte: ">= ?", lt: "< ?", lte: "<= ?",
        between: "BETWEEN ? AND ?", in: `IN (${args.map(() => "?").join(",")})`, is_not_null: "IS NOT NULL",
      };
      const detail = db.prepare(`SELECT SUM(amount) AS total FROM sales WHERE "${filter.column}" ${operators[filter.op]}`);
      expect(detail.get(...args)?.total).toBe(expected);
    };
    for (const bound of ["0.00001", "1E-5"]) check(units, "gt", [bound], 4);
    check(units, "gte", ["-0.00001"], 6);
    check(units, "lt", ["-0.00001"], 1);
    check(units, "lte", ["0.00001"], 3);
    check(units, "between", ["-1.00001", "1.00001"], 7);
    check(units, "between", ["0.1", "0.9"], null);
    check(units, "eq", ["0.5"], null);
    check(units, "ne", ["-0.5"], 7);
    check(units, "in", ["-.5", ".5"], null);
    check(account, "eq", ["9007199254740993.0"], 2);
    check(account, "in", ["9007199254740993.0", "9007199254740994", "-0.5"], 6);
    check(dim("rate", { data_type: "NUMERIC(12,7)" }), "eq", ["1E-7"], 6);
    check(dim("code", { data_type: "TEXT" }), "eq", ["1E-7"], 2);
  } finally {
    db.close();
  }
});

it("reads each end of a timestamp range on its own: a day covers the whole day, a time stays as written", () => {
  const db = new DatabaseSync(":memory:");
  const orderedAt = dim("ordered_at", { is_time_dim: true, data_type: "timestamp" });
  const value = measure("amount");
  const selection = { ...value, _baseName: value.name, _alias: "total", _agg: "sum" } as PivotColumnMeasure;
  try {
    db.exec(`CREATE TABLE sales (ordered_at TEXT, amount INTEGER);
      INSERT INTO sales VALUES ('2024-01-01 11:59:00', 16), ('2024-01-01 12:00:00', 1),
        ('2024-01-31 00:00:00', 2), ('2024-01-31 18:00:00', 4), ('2024-02-01 00:00:00', 8),
        ('0099-01-31 10:00:00', 32), ('0099-02-01 00:00:00', 64)`);
    const execute = (op: Slicer["op"], values: string[]) => {
      const sql = buildPivotSql({ slug: "sales" } as Model, [selection], [], [],
        [{ dimensionId: orderedAt.id, op, values }], [orderedAt]);
      return db.prepare(sql).get()?.total ?? null;
    };
    expect(execute("between", ["2024-01-01 12:00:00", "2024-01-31"])).toBe(7);
    expect(execute("between", ["2024-01-01", "2024-01-31 12:00:00"])).toBe(19);
    expect(execute("gt", ["2024-01-31 12:00:00"])).toBe(12);
    // A year below 100 is a calendar day like any other.
    expect(execute("eq", ["0099-01-31"])).toBe(32);
    expect(execute("lte", ["0099-01-31"])).toBe(32);
  } finally {
    db.close();
  }
});

function dim(name: string, overrides: Partial<Dimension> = {}): Dimension {
  return {
    id: name,
    name,
    display_name: name,
    source_column_id: null,
    source_column_name: null,
    source_table_id: null,
    source_table_alias: null,
    source_table_display_name: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    hierarchy: null,
    is_time_dim: false,
    time_grain: null,
    redundant_partner: null,
    ...overrides,
  };
}

function measure(
  name: string,
  overrides: Partial<Measure> = {},
): Measure {
  return {
    id: name,
    name,
    display_name: name,
    model_id: "m",
    source_table_id: null,
    default_agg: "sum",
    format_string: null,
    variants: [],
    ...overrides,
  } as Measure;
}

/**
 * Build a single pivot column measure for the new buildPivotSql signature.
 * Mirrors buildColumnMeasures: name === alias, _agg upper-case, _baseName the
 * source column. ``idx`` keeps aliases unique across duplicate (measure, agg).
 */
function col(
  baseName: string,
  agg = "SUM",
  idx = 0,
  overrides: Partial<PivotColumnMeasure> = {},
): PivotColumnMeasure {
  const A = agg.toUpperCase();
  const alias = columnAlias(baseName, A, idx);
  return {
    ...measure(baseName),
    name: alias,
    _alias: alias,
    _agg: A,
    _baseName: baseName,
    _measureId: baseName,
    ...overrides,
  } as PivotColumnMeasure;
}

const model = { slug: "orders" } as Model;

describe("buildPivotSql — slicer operators", () => {
  it("generates date range slicer with BETWEEN", () => {
    const d = dim("order_date", { is_time_dim: true });
    const slicers: Slicer[] = [
      { dimensionId: "order_date", op: "between", values: ["2024-01-01", "2024-12-31"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain("BETWEEN '2024-01-01' AND '2024-12-31'");
  });

  it("generates >= operator", () => {
    const d = dim("amount");
    const slicers: Slicer[] = [
      { dimensionId: "amount", op: "gte", values: ["100"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain('"amount" >= \'100\'');
  });

  it("generates <= operator", () => {
    const d = dim("amount");
    const slicers: Slicer[] = [
      { dimensionId: "amount", op: "lte", values: ["500"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain('"amount" <= \'500\'');
  });

  it("generates > operator", () => {
    const d = dim("price");
    const slicers: Slicer[] = [
      { dimensionId: "price", op: "gt", values: ["50"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain('"price" > \'50\'');
  });

  it("generates < operator", () => {
    const d = dim("price");
    const slicers: Slicer[] = [
      { dimensionId: "price", op: "lt", values: ["200"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain('"price" < \'200\'');
  });

  it("generates <> (not equal) operator", () => {
    const d = dim("region");
    const slicers: Slicer[] = [
      { dimensionId: "region", op: "ne", values: ["APAC"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain('"region" <> \'APAC\'');
  });

  it("combines multiple range operators", () => {
    const d = dim("amount");
    const slicers: Slicer[] = [
      { dimensionId: "amount", op: "gte", values: ["100"] },
      { dimensionId: "amount", op: "lte", values: ["500"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d, d]);
    expect(sql).toContain('>= \'100\'');
    expect(sql).toContain('<= \'500\'');
    expect(sql).toContain(" AND ");
  });

  it("skips operator with empty value", () => {
    const d = dim("amount");
    const slicers: Slicer[] = [
      { dimensionId: "amount", op: "gte", values: [] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).not.toContain("WHERE");
  });
});

describe("buildPivotSql — measure aggregation (Bug-150)", () => {
  it("wraps measure with SUM", () => {
    const sql = buildPivotSql(model, [col("base_amount", "SUM")], [], [], [], []);
    expect(sql).toBe(
      'SELECT SUM("base_amount") AS "base_amount__sum__0" FROM "orders"',
    );
  });

  it("wraps measure with AVG", () => {
    const sql = buildPivotSql(model, [col("unit_price", "AVG")], [], [], [], []);
    expect(sql).toContain('AVG("unit_price")');
  });

  it("wraps measure with MIN", () => {
    const sql = buildPivotSql(model, [col("amount", "MIN")], [], [], [], []);
    expect(sql).toContain('MIN("amount")');
  });

  it("wraps measure with MAX", () => {
    const sql = buildPivotSql(model, [col("amount", "MAX")], [], [], [], []);
    expect(sql).toContain('MAX("amount")');
  });

  it("wraps measure with COUNT", () => {
    const sql = buildPivotSql(model, [col("order_id", "COUNT")], [], [], [], []);
    expect(sql).toContain('COUNT("order_id")');
  });

  it("wraps count_distinct as COUNT(DISTINCT ...)", () => {
    const sql = buildPivotSql(
      model,
      [col("customer_id", "COUNT_DISTINCT")],
      [],
      [],
      [],
      [],
    );
    expect(sql).toContain('COUNT(DISTINCT "customer_id")');
  });

  it("emits COUNT(*) for the record-count column", () => {
    const rc = col("__record_count__", "COUNT", 0, { _recordCount: true });
    const sql = buildPivotSql(model, [rc], [], [], [], []);
    expect(sql).toBe(
      'SELECT COUNT(*) AS "__record_count____count__0" FROM "orders"',
    );
  });

  it("assigns unique aliases when the same measure repeats under different aggs", () => {
    const cols = [
      col("revenue", "SUM", 0),
      col("revenue", "AVG", 1),
      col("revenue", "MAX", 2),
    ];
    const sql = buildPivotSql(model, cols, [], [], [], []);
    expect(sql).toContain('SUM("revenue") AS "revenue__sum__0"');
    expect(sql).toContain('AVG("revenue") AS "revenue__avg__1"');
    expect(sql).toContain('MAX("revenue") AS "revenue__max__2"');
  });

  it.each([true, false])("keeps model-defined statistics at the pivot grain (with rows: %s)", (withRows) => {
    const closing = measure("closing", { default_agg: "sum", semi_additive_behavior: "last_non_empty" });
    const median = measure("median", { default_agg: "p50" });
    const revenue = measure("revenue");
    // A saved percentile token is not a dropdown function, even when the
    // measure's default has since changed.
    const columns = buildColumnMeasures([
      { measureId: closing.id, agg: "" },
      { measureId: median.id, agg: "" },
      { measureId: closing.id, agg: "SUM" },
      { measureId: median.id, agg: "P90" },
      { measureId: revenue.id, agg: "P50" },
    ], [closing, median, revenue], (key) => key);
    const sql = buildPivotSql(model, columns, withRows ? [dim("region")] : [], []);

    expect(columns.map(column => column._agg)).toEqual(["", "", "SUM", "", ""]);
    expect(sql).toContain('"closing" AS "' + columns[0]._alias + '"');
    expect(sql).toContain('"median" AS "' + columns[1]._alias + '"');
    expect(sql).toContain('SUM("closing") AS "' + columns[2]._alias + '"');
    expect(sql).toContain('"median" AS "' + columns[3]._alias + '"');
    expect(sql).toContain('"revenue" AS "' + columns[4]._alias + '"');
    expect(sql).not.toMatch(/\bP\d\d\(/i);
    expect(sql).toContain(withRows ? 'GROUP BY "region"' : "GROUP BY ()");
  });

  it("includes aggregate in SELECT alongside dimensions and GROUP BY", () => {
    const d = dim("region");
    const sql = buildPivotSql(model, [col("revenue", "SUM")], [d], [], [], []);
    expect(sql).toBe(
      'SELECT "region", SUM("revenue") AS "revenue__sum__0" FROM "orders" GROUP BY "region"',
    );
  });

  it("produces no GROUP BY when no dimensions are selected", () => {
    const sql = buildPivotSql(model, [col("revenue", "SUM")], [], [], [], []);
    expect(sql).not.toContain("GROUP BY");
    expect(sql).toContain('SUM("revenue")');
  });

  it("de-duplicates dimensions across rows and columns", () => {
    const d = dim("country");
    const sql = buildPivotSql(model, [col("revenue", "SUM")], [d], [d], [], []);
    const matches = sql.match(/"country"/g);
    expect(matches).toHaveLength(2); // once in SELECT, once in GROUP BY
  });

  it("handles multiple row and column dimensions with aggregate", () => {
    const d1 = dim("region");
    const d2 = dim("year");
    const d3 = dim("channel");
    const sql = buildPivotSql(
      model,
      [col("revenue", "SUM")],
      [d1, d2],
      [d3],
      [],
      [],
    );
    expect(sql).toContain('"region"');
    expect(sql).toContain('"year"');
    expect(sql).toContain('"channel"');
    expect(sql).toContain('SUM("revenue")');
    expect(sql).toContain('GROUP BY "region", "year", "channel"');
  });

  it("combines aggregate with WHERE slicers", () => {
    const d = dim("region");
    const slicers: Slicer[] = [
      { dimensionId: "region", op: "eq", values: ["EMEA"] },
    ];
    const sql = buildPivotSql(model, [col("revenue")], [d], [], slicers, [d]);
    expect(sql).toContain('SUM("revenue")');
    expect(sql).toContain("WHERE");
    expect(sql).toContain("'EMEA'");
    expect(sql).toContain('GROUP BY "region"');
  });
});

describe("buildPivotSql — measure aliases preserved for all dialects (Bug-5174)", () => {
  // The pivot builder emits dialect-neutral ANSI SQL with dialect "postgresql"
  // (Bug-907 note in sql.ts); the query-router translates to the target source
  // dialect (BigQuery, SQL Server, etc.). Regardless of the eventual target,
  // every measure column must keep its `AS "<alias>"` clause so the exported /
  // routed pivot SQL never loses its measure column names.
  it("keeps AS alias on a plain aggregate measure (BigQuery target)", () => {
    const sql = buildPivotSql(model, [col("revenue", "SUM")], [], [], [], []);
    expect(sql).toContain('SUM("revenue") AS "revenue__sum__0"');
  });

  it("keeps AS alias on the record-count column", () => {
    const rc = col("__record_count__", "COUNT", 0, { _recordCount: true });
    const sql = buildPivotSql(model, [rc], [], [], [], []);
    expect(sql).toContain('COUNT(*) AS "__record_count____count__0"');
  });

  it("forwards valid quoted-identifier and keyword-literal scratchpad expressions and refuses empty ones", () => {
    const quoted = col("margin", "SUM", 0, { _scratchpad: true, expression: 'SUM("update") + SUM("union")' });
    expect(buildPivotSql(model, [quoted], [], [])).toContain('(SUM("update") + SUM("union")) AS "margin__sum__0"');
    const literal = col("filtered", "SUM", 0, {
      _scratchpad: true,
      expression: "SUM(CASE WHEN status = 'UPDATE' AND region = 'UNION' AND note = 'a; -- (b' THEN amount ELSE 0 END)",
    });
    expect(buildPivotSql(model, [literal], [], [])).toContain(
      `(SUM(CASE WHEN status = 'UPDATE' AND region = 'UNION' AND note = 'a; -- (b' THEN amount ELSE 0 END)) AS "filtered__sum__0"`,
    );
    for (const expression of ["", "   ", undefined]) {
      expect(() => buildPivotSql(model, [{ ...quoted, expression: expression as string }], [], [])).toThrow();
    }
  });

  it("keeps AS alias on a scratchpad expression measure", () => {
    const sp = col("margin_ratio", "SUM", 0, {
      _scratchpad: true,
      expression: "SUM(margin) / NULLIF(SUM(revenue), 0)",
    });
    const sql = buildPivotSql(model, [sp], [], [], [], []);
    expect(sql).toContain('AS "margin_ratio__sum__0"');
  });

  it("keeps a distinct AS alias on every column when several measures coexist", () => {
    const cols = [
      col("revenue", "SUM", 0),
      col("__record_count__", "COUNT", 1, { _recordCount: true }),
      col("orders", "COUNT_DISTINCT", 2),
    ];
    const sql = buildPivotSql(model, cols, [dim("region")], [], [], []);
    // One AS clause per measure column (dimensions carry no alias).
    const aliasClauses = sql.match(/ AS "/g) ?? [];
    expect(aliasClauses).toHaveLength(3);
    expect(sql).toContain('SUM("revenue") AS "revenue__sum__0"');
    expect(sql).toContain('COUNT(*) AS "__record_count____count__1"');
    expect(sql).toContain('COUNT(DISTINCT "orders") AS "orders__count_distinct__2"');
  });

  it("emits no dialect-specific (BigQuery backtick) quoting (Bug-907 / Bug-5174)", () => {
    const sql = buildPivotSql(model, [col("revenue", "SUM")], [dim("region")], [], [], []);
    expect(sql).not.toContain("`");
  });
});
