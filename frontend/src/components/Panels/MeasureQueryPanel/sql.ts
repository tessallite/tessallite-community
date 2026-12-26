/**
 * Pivot SQL builder for the MeasureQueryPanel.
 *
 * Architectural note (Bug-907): SQL produced here uses ANSI/PostgreSQL-style
 * double-quoted identifiers and standard SQL syntax.  It is sent to the
 * query-router as ``raw_query`` with ``dialect: "postgresql"``.  The
 * query-router parses, binds against the semantic model, and rewrites to
 * the target source dialect before execution.  Dialect-specific syntax
 * (BigQuery backticks, SQL Server bracket quoting, etc.) must NOT be
 * emitted here — the router is the single point of dialect translation.
 */
import type { Dimension, Model } from "../../../api/types";
import { exactDecimalText, parseExactDecimal } from "../../../utils/exactDecimal";
import { maxExpandedDigits } from "./numericSlicerLimits.json";
import type { Slicer } from "./types";
import type { PivotColumnMeasure } from "./measureColumns";
import {
  decimalText,
  isBooleanType,
  isDateAnchorType,
  isIntegerType,
  isNumericType,
  isTimestampType,
} from "@tessallite/shared-ui/utils/dataType";

function quoteIdent(name: string): string {
  return `"${name.replace(/"/g, '""')}"`;
}

function quoteValue(v: string): string {
  return `'${v.replace(/'/g, "''")}'`;
}

/**
 * A slicer value is typed by its dimension's declared type: a number or a
 * true/false value is sent as such, everything else as text. Text that does
 * not spell a value of the declared type stays text, for the router to refuse.
 */
export type TypedSlicerValue =
  | { kind: "number"; text: string }
  | { kind: "boolean"; value: boolean }
  | { kind: "text"; text: string };

export class NumericSlicerRangeError extends RangeError {}

export function typedSlicerValue(dim: Dimension, value: string): TypedSlicerValue {
  if (isNumericType(dim.data_type ?? undefined)) {
    // Only declared numbers can discard integer padding. Generic conversion
    // must continue to preserve identifiers such as postal codes.
    const text = decimalText(value.trim().replace(/^([+-]?)0+(?=\d)/, "$1"));
    if (text !== null) {
      // The router accepts only plain decimal literals. Bound the result before
      // padding, even when the exponent itself fits in a safe integer.
      if (/[eE]/.test(text)) {
        const decimal = parseExactDecimal(text);
        if (!decimal) throw new NumericSlicerRangeError();
        const digits = decimal.coefficient.toString().replace(/^-/, "").length;
        if (Math.max(digits, digits - decimal.scale, decimal.scale + 1) > maxExpandedDigits) {
          throw new NumericSlicerRangeError();
        }
        return { kind: "number", text: exactDecimalText(decimal) };
      }
      return { kind: "number", text: text.replace(/^\+|\.$/g, "") };
    }
  }
  if (isBooleanType(dim.data_type)) {
    const word = value.trim().toLowerCase();
    if (word === "true" || word === "false") return { kind: "boolean", value: word === "true" };
  }
  return { kind: "text", text: value };
}

function sqlValue(dim: Dimension, value: string): string {
  const typed = typedSlicerValue(dim, value);
  if (typed.kind === "number") return typed.text;
  if (typed.kind === "boolean") return typed.value ? "TRUE" : "FALSE";
  return quoteValue(typed.text);
}

/**
 * The slicer offers a calendar date control for a time dimension of a date or
 * timestamp type. On a timestamp the chosen date stands for the whole day.
 */
export function slicerDateKind(dim: Dimension): "date" | "timestamp" | null {
  if (!dim.is_time_dim || !isDateAnchorType(dim.data_type)) return null;
  return isTimestampType(dim.data_type) ? "timestamp" : "date";
}

const CALENDAR_DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

/** The calendar day after ``day`` (YYYY-MM-DD), or null when it is not a valid day. */
export function nextCalendarDay(day: string): string | null {
  const match = CALENDAR_DAY.exec(day.trim());
  if (!match) return null;
  const [year, month, date] = match.slice(1).map(Number);
  // setUTCFullYear keeps a year below 100 as written; Date.UTC would read it as 19xx.
  const at = new Date(0);
  at.setUTCFullYear(year, month - 1, date);
  if (at.getUTCFullYear() !== year || at.getUTCMonth() !== month - 1 || at.getUTCDate() !== date) return null;
  at.setUTCDate(at.getUTCDate() + 1);
  const pad = (part: number, width: number) => String(part).padStart(width, "0");
  return `${pad(at.getUTCFullYear(), 4)}-${pad(at.getUTCMonth() + 1, 2)}-${pad(at.getUTCDate(), 2)}`;
}

/** One side of a timestamp comparison: the operator and the value it compares with. */
export type TimestampBound = { op: ">=" | ">" | "<" | "<="; value: string };

/** The lower side of a range from ``value``: a calendar day starts at its midnight. */
function lowerBound(value: string, inclusive: boolean): TimestampBound {
  const day = value.trim();
  const next = nextCalendarDay(day);
  if (next === null) return { op: inclusive ? ">=" : ">", value };
  return inclusive ? { op: ">=", value: day } : { op: ">=", value: next };
}

/** The upper side of a range up to ``value``: a calendar day runs to the next midnight. */
function upperBound(value: string, inclusive: boolean): TimestampBound {
  const day = value.trim();
  const next = nextCalendarDay(day);
  if (next === null) return { op: inclusive ? "<=" : "<", value };
  return inclusive ? { op: "<", value: next } : { op: "<", value: day };
}

/**
 * A comparison on a timestamp in which a value written as a calendar day
 * stands for that whole day. Each value is read on its own: a calendar day
 * from its start up to, not including, the start of the next day; a value with
 * a time of day exactly as written. ``lower`` and ``upper`` are combined with
 * AND; for "not equal" the caller negates the pair. Null when the slicer is not
 * on a timestamp or none of its values is a calendar day; such a slicer keeps
 * its values as written.
 */
export function timestampDayRange(
  dim: Dimension,
  s: Slicer,
): { lower?: TimestampBound; upper?: TimestampBound } | null {
  if (slicerDateKind(dim) !== "timestamp") return null;
  const first = s.values[0] ?? "";
  const isDay = (value: string) => nextCalendarDay(value) !== null;
  switch (s.op) {
    case "eq":
    case "ne":
      return isDay(first) ? { lower: lowerBound(first, true), upper: upperBound(first, true) } : null;
    case "between": {
      const last = s.values[1] ?? "";
      if (!first.trim() || !last.trim()) return null;
      return isDay(first) || isDay(last)
        ? { lower: lowerBound(first, true), upper: upperBound(last, true) }
        : null;
    }
    case "gt":
      return isDay(first) ? { lower: lowerBound(first, false) } : null;
    case "gte":
      return isDay(first) ? { lower: lowerBound(first, true) } : null;
    case "lt":
      return isDay(first) ? { upper: upperBound(first, false) } : null;
    case "lte":
      return isDay(first) ? { upper: upperBound(first, true) } : null;
    default:
      return null;
  }
}

/**
 * "In" over calendar days on a timestamp, as one "equals" per member, so each
 * day stands for the whole day. Null for every other slicer.
 */
export function timestampDayMembers(dim: Dimension, s: Slicer): Slicer[] | null {
  if (s.op !== "in" || slicerDateKind(dim) !== "timestamp") return null;
  if (!s.values.some(value => nextCalendarDay(value) !== null)) return null;
  return s.values.map(value => ({ ...s, op: "eq" as const, values: [value] }));
}

function timestampRangeSql(
  col: string,
  s: Slicer,
  range: { lower?: TimestampBound; upper?: TimestampBound },
): string {
  const compare = (bound: TimestampBound) => `${col} ${bound.op} ${quoteValue(bound.value)}`;
  if (s.op === "ne") {
    // Outside the day: before its start, or from the start of the next day.
    return `(${col} < ${quoteValue(range.lower!.value)} OR ${col} >= ${quoteValue(range.upper!.value)})`;
  }
  const parts = [range.lower, range.upper]
    .filter((bound): bound is TimestampBound => bound !== undefined)
    .map(compare);
  return parts.length === 1 ? parts[0] : `(${parts.join(" AND ")})`;
}

function hasSlicerValues(s: Slicer): boolean {
  const needsFirst = s.op !== "eq" && s.op !== "ne" && s.op !== "in" && s.op !== "is_null" && s.op !== "is_not_null";
  if (needsFirst && (s.values.length === 0 || !s.values[0])) return false;
  if (s.op === "between" && (s.values.length < 2 || !s.values[1])) return false;
  if ((s.op === "eq" || s.op === "ne" || s.op === "in") && s.values.length === 0) return false;
  return true;
}

/** Express the comparison in whole members for both SQL and drill. Quoted
 * drill operands on integer dimensions must themselves be integers. */
export function integerSlicer(dim: Dimension, slicer: Slicer): Slicer {
  const { op, values } = slicer;
  if (!isIntegerType(dim.data_type) || !hasSlicerValues(slicer)
    || op === "like" || op === "is_null" || op === "is_not_null") return slicer;

  // typedSlicerValue has already bounded and expanded any scientific spelling.
  const member = (raw: string) => {
    const typed = typedSlicerValue(dim, raw);
    if (typed.kind !== "number") return { exact: raw, lower: raw, upper: raw };
    const [whole, fraction] = typed.text.split(".");
    const truncated = BigInt(whole === "-" || !whole ? "0" : whole);
    if (!fraction || !/[1-9]/.test(fraction)) {
      const exact = String(truncated);
      return { exact, lower: exact, upper: exact };
    }
    const floor = typed.text.startsWith("-") ? truncated - 1n : truncated;
    return { exact: null, lower: String(floor + 1n), upper: String(floor) };
  };

  // An inverted interval matches no member, including NULL.
  const empty: Slicer = { ...slicer, op: "between", values: ["1", "0"] };
  if (op === "in") {
    const members = values.map(v => member(v).exact).filter((v): v is string => v !== null);
    return members.length ? { ...slicer, values: members } : empty;
  }
  if (op === "between") {
    return { ...slicer, values: [member(values[0]).lower, member(values[1]).upper] };
  }
  const { exact, lower, upper } = member(values[0]);
  if (exact !== null) return { ...slicer, values: [exact] };
  if (op === "eq") return empty;
  if (op === "ne") return { ...slicer, op: "is_not_null", values: [] };
  const above = op === "gt" || op === "gte";
  return { ...slicer, op: above ? "gte" : "lte", values: [above ? lower : upper] };
}

function slicerToSql(dim: Dimension, s: Slicer): string {
  const days = timestampDayMembers(dim, s);
  if (days) return `(${days.map(day => slicerToSql(dim, day)).join(" OR ")})`;
  const col = quoteIdent(dim.name);
  const value = (v: string) => sqlValue(dim, v);
  const dayRange = timestampDayRange(dim, s);
  if (dayRange) return timestampRangeSql(col, s, dayRange);
  switch (s.op) {
    case "eq":
      return `${col} = ${value(s.values[0])}`;
    case "ne":
      return `${col} <> ${value(s.values[0])}`;
    case "gt":
      return `${col} > ${value(s.values[0])}`;
    case "gte":
      return `${col} >= ${value(s.values[0])}`;
    case "lt":
      return `${col} < ${value(s.values[0])}`;
    case "lte":
      return `${col} <= ${value(s.values[0])}`;
    case "in":
      return `${col} IN (${s.values.map(value).join(", ")})`;
    case "between":
      return `${col} BETWEEN ${value(s.values[0])} AND ${value(s.values[1])}`;
    case "like":
      return `${col} LIKE ${quoteValue(s.values[0])}`;
    case "is_null":
      return `${col} IS NULL`;
    case "is_not_null":
      return `${col} IS NOT NULL`;
  }
}

/** The effective predicates shared by execution and compatibility context. */
export function activeSlicers(slicers: Slicer[], dimensions: Dimension[]) {
  const dimsById = new Map(dimensions.map(dimension => [dimension.id, dimension]));
  return slicers.flatMap(slicer => {
    const dimension = dimsById.get(slicer.dimensionId);
    return dimension && hasSlicerValues(slicer) ? [{ dimension, slicer }] : [];
  });
}

export function buildPivotSql(
  model: Model,
  columns: PivotColumnMeasure[],
  rowDims: Dimension[],
  colDims: Dimension[],
  slicers: Slicer[] = [],
  slicerDims: Dimension[] = [],
): string {
  const slug = model.slug;
  const groupNames: string[] = [];
  const seen = new Set<string>();
  for (const d of [...rowDims, ...colDims]) {
    if (seen.has(d.id)) continue;
    seen.add(d.id);
    groupNames.push(d.name);
  }
  const selectCols = groupNames.map(quoteIdent);
  let hasBareMeasure = false;
  for (const m of columns) {
    const alias = quoteIdent(m._alias);
    if (m._recordCount) {
      selectCols.push(`COUNT(*) AS ${alias}`);
    } else if (m._scratchpad) {
      const expression = m.expression?.trim();
      if (!expression) throw new Error("Expression is empty");
      selectCols.push(`(${expression}) AS ${alias}`);
    } else {
      const base = quoteIdent(m._baseName);
      if (!m._agg) {
        selectCols.push(`${base} AS ${alias}`);
        hasBareMeasure = true;
      } else {
        const aggCol = m._agg === "COUNT_DISTINCT"
          ? `COUNT(DISTINCT ${base})`
          : `${m._agg}(${base})`;
        selectCols.push(`${aggCol} AS ${alias}`);
      }
    }
  }
  let sql = `SELECT ${selectCols.join(", ")} FROM ${quoteIdent(slug)}`;

  const predicates = activeSlicers(slicers, slicerDims).map(({ dimension, slicer }) => slicerToSql(dimension, integerSlicer(dimension, slicer)));
  if (predicates.length > 0) {
    sql += ` WHERE ${predicates.join(" AND ")}`;
  }
  if (groupNames.length > 0) {
    sql += ` GROUP BY ${groupNames.map(quoteIdent).join(", ")}`;
  } else if (hasBareMeasure) {
    // The empty grouping requests a single total at the measure's model definition.
    sql += " GROUP BY ()";
  }
  return sql;
}
