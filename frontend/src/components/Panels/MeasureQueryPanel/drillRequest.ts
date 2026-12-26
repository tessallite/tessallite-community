import type {
  Dimension,
  DrillThroughFilter,
  DrillThroughRequest,
} from "../../../api/types";
import type { PivotColumnMeasure } from "./measureColumns";
import type { CellCoord, Slicer } from "./types";
import { decimalForJson, exactDecimalText, parseExactDecimal } from "../../../utils/exactDecimal";
import { isNumericType } from "@tessallite/shared-ui/utils/dataType";
import {
  integerSlicer, NumericSlicerRangeError, timestampDayMembers, timestampDayRange, typedSlicerValue,
  type TimestampBound,
} from "./sql";

export function buildInitialGroupingLevels(
  coord: CellCoord,
  rowDims: Dimension[],
  colDims: Dimension[],
): DrillThroughFilter[] {
  const levels: DrillThroughFilter[] = [];
  rowDims.slice(0, coord.rowValues.length).forEach((dimension, index) => {
    levels.push({ column: dimension.name, op: "eq", value: drillMember(dimension, coord.rowValues[index]) });
  });
  colDims.slice(0, coord.colValues.length).forEach((dimension, index) => {
    levels.push({ column: dimension.name, op: "eq", value: drillMember(dimension, coord.colValues[index]) });
  });
  return levels;
}

/**
 * A displayed member as a drill coordinate. A number that arrives, or that
 * JSON would write, in scientific notation is written out in plain decimals,
 * the only spelling the router accepts for a numeric dimension. Every other
 * member travels exactly as it was read.
 */
export function drillMember(dimension: Dimension | undefined, value: unknown): unknown {
  if (!dimension || !isNumericType(dimension.data_type ?? undefined)) return value;
  if (typeof value !== "number" && typeof value !== "string") return value;
  if (typeof value === "number" ? !/e/i.test(String(value)) && (value === 0 || Math.abs(value) >= 1e-4) : !/e/i.test(value)) {
    return value;
  }
  try {
    return drillValue(dimension, String(value));
  } catch (err) {
    // Too long to write out: the router reports the member it cannot read.
    if (err instanceof NumericSlicerRangeError) return value;
    throw err;
  }
}

/** A slicer value in the JSON type of its dimension, as the pivot's SQL sends it. */
function drillValue(dimension: Dimension, value: string): unknown {
  const typed = typedSlicerValue(dimension, value);
  if (typed.kind === "boolean") return typed.value;
  if (typed.kind === "number") {
    const number = decimalForJson(typed.text);
    if (typeof number === "string" || number === 0) return number;
    // Python spells floats below 1e-4 with an exponent. JSON also switches
    // to exponents at 1e21. The router requires plain decimal member keys.
    if (Math.abs(number) >= 1e-4 && Math.abs(number) < 1e21) return number;
    // Expand only the finite round-tripped number, never an untrusted exponent.
    return exactDecimalText(parseExactDecimal(String(number))!);
  }
  return typed.text;
}

const DRILL_OP: Record<TimestampBound["op"], DrillThroughFilter["op"]> = {
  ">=": "gte",
  ">": "gt",
  "<": "lt",
  "<=": "lte",
};

/**
 * Drill filters are combined with AND, so "not equal to a day" on a timestamp,
 * which the pivot sends as "before the day OR from the next day", has no drill
 * form; nor does a list of several days. Such a drill is refused rather than listing rows the cell left out.
 */
export function buildSlicerFilters(
  slicers: Slicer[],
  dimensionsById: Map<string, Dimension>,
): DrillThroughFilter[] | null {
  const filters: DrillThroughFilter[] = [];
  for (const input of slicers) {
    const dimension = dimensionsById.get(input.dimensionId);
    if (!dimension) continue;
    // A list of one day is that day; several need an OR, like "not equal".
    const days = timestampDayMembers(dimension, input);
    if (days && days.length > 1) return null;
    const slicer = integerSlicer(dimension, days?.[0] ?? input);
    const column = dimension.name;
    const value = (text: string) => drillValue(dimension, text);
    const op = slicer.op === "ne" ? "neq" : slicer.op;
    const dayRange = timestampDayRange(dimension, slicer);
    if (dayRange && op === "neq") return null;
    if (dayRange) {
      // Same timestamp range as the pivot's own SQL (sql.ts).
      for (const bound of [dayRange.lower, dayRange.upper]) {
        if (bound) filters.push({ column, op: DRILL_OP[bound.op], value: bound.value });
      }
    } else if (op === "is_null" || op === "is_not_null") {
      filters.push({ column, op });
    } else if (op === "in") {
      if (slicer.values.length > 0) filters.push({ column, op, value: slicer.values.map(value) });
    } else if (op === "between") {
      if (slicer.values.length >= 2 && slicer.values[0] && slicer.values[1]) {
        filters.push({ column, op, value: [value(slicer.values[0]), value(slicer.values[1])] });
      }
    } else if (op === "like") {
      if (slicer.values[0]) filters.push({ column, op, value: slicer.values[0] });
    } else if (op === "eq" || op === "neq" ? slicer.values.length > 0 : slicer.values[0]) {
      // Same rule as the pivot's own SQL (sql.ts): equality keeps the
      // empty-text member; range and pattern operators need a value.
      filters.push({ column, op, value: value(slicer.values[0]) });
    }
  }
  return filters;
}

type DrillInvocationInput = {
  measure: PivotColumnMeasure;
  groupingLevels: DrillThroughFilter[];
  filters: DrillThroughFilter[];
  limit: number;
  cursor?: string | null;
  hierarchyId?: string | null;
  forceLive?: boolean;
};

export function buildDrillInvocation(input: DrillInvocationInput): {
  measureId: string;
  request: DrillThroughRequest;
} {
  const selectedAggregation = input.measure._agg;
  const overrideAggregation = !input.measure._scratchpad &&
    (selectedAggregation === "" && input.measure.semi_additive_behavior
      ? "AS_DEFINED" : selectedAggregation);
  return {
    measureId: input.measure._measureId ?? input.measure.id,
    request: {
      grouping_levels: input.groupingLevels,
      ...(input.filters.length > 0 ? { filters: input.filters } : {}),
      limit: input.limit,
      ...(input.cursor ? { cursor: input.cursor } : {}),
      ...(input.hierarchyId ? { hierarchy_id: input.hierarchyId } : { detail_rows: true }),
      ...(input.forceLive ? { force_route: "source" as const } : {}),
      ...(overrideAggregation ? { override_agg: overrideAggregation } : {}),
    },
  };
}
