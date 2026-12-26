import type { PivotSort } from "../../../../api/client";
import type { Measure } from "../../../../api/types";
import { cellLookupKey, cellMeasureValue, memberCaptionText } from "../pivot";
import type { PivotColumnMeasure } from "../measureColumns";
import type { PivotModel } from "../types";
import type { TotalsModel } from "../totals";
import { compareExactDecimal, parseExactDecimal } from "../../../../utils/exactDecimal";

export type ResolvedPivotSort = {
  measureName: string;
  measureIndex: number;
  ckIndex: number | "grand";
  dir: "asc" | "desc";
};

function tupleKey(parts: string[]): string {
  return JSON.stringify(parts);
}

function compareForSort(a: unknown, b: unknown): number {
  const aMissing = a === null || a === undefined;
  const bMissing = b === null || b === undefined;
  if (aMissing && bMissing) return 0;
  if (aMissing) return 1;
  if (bMissing) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  const left = typeof a === "string" ? parseExactDecimal(a) : null;
  const right = typeof b === "string" ? parseExactDecimal(b) : null;
  if (left && right) return compareExactDecimal(left, right);
  return String(a).localeCompare(String(b));
}

/** The grid and fresh exports use the same row ordering, never old row keys. */
export function sortedPivotRows(
  model: PivotModel,
  measures: Measure[],
  sort: PivotSort | null,
  totals?: Map<string, TotalsModel | null>,
): string[][] {
  const active = resolvePivotSort(sort, measures, model.colKeys);
  const src = model.rowKeys;
  if (!active || src.length === 0) return src;
  const measure = measures[active.measureIndex];
  const column = active.ckIndex === "grand" ? null : model.colKeys[active.ckIndex];
  if (active.ckIndex !== "grand" && !column) return src;
  const rowIndices = new Map(src.map((key, index) => [tupleKey(key), index]));
  function value(key: string[]): unknown {
    if (active!.ckIndex === "grand") {
      const index = rowIndices.get(tupleKey(key));
      const total = index === undefined ? undefined : totals?.get(measure.name)?.grandCol[index];
      return typeof total === "symbol" ? undefined : total;
    }
    const cell = model.byKey.get(cellLookupKey(key, column ?? []));
    return cellMeasureValue(cell, measure.name, measures[0]?.name);
  }
  const groups = new Map<string, string[][]>();
  for (const key of src) {
    const head = key[0] ?? "";
    const group = groups.get(head);
    if (group) group.push(key);
    else groups.set(head, [key]);
  }
  const sign = active.dir === "asc" ? 1 : -1;
  return [...groups.values()].flatMap(group => group.sort((a, b) => sign * compareForSort(value(a), value(b))));
}

function sortAggregation(measure: Measure & Partial<PivotColumnMeasure>): string {
  if (measure._agg === "") return "AS_DEFINED";
  return (measure._agg ?? measure.default_agg ?? "SUM").toUpperCase();
}

export function pivotSortMeasureIdentity(
  measures: Measure[],
  index: number,
): PivotSort["measure"] {
  const measure = measures[index] as Measure & Partial<PivotColumnMeasure>;
  const measureId = measure._measureId ?? measure.id;
  const aggregation = sortAggregation(measure);
  let occurrence = 0;
  for (let priorIndex = 0; priorIndex < index; priorIndex += 1) {
    const prior = measures[priorIndex] as Measure & Partial<PivotColumnMeasure>;
    if (
      (prior._measureId ?? prior.id) === measureId &&
      sortAggregation(prior) === aggregation
    ) occurrence += 1;
  }
  return { measureId, aggregation, occurrence };
}

export function restorePivotSort(
  sort: PivotSort | null,
  measures: PivotColumnMeasure[],
  columnKeys: string[][],
  historicalMeasures?: PivotColumnMeasure[],
): PivotSort | null {
  if (!sort) return null;
  const resolved = resolvePivotSort(sort, historicalMeasures ?? measures, columnKeys);
  return resolved
    ? { ...sort, measure: pivotSortMeasureIdentity(measures, resolved.measureIndex) }
    : null;
}

export function resolvePivotSort(
  sort: PivotSort | null,
  measures: Measure[],
  columnKeys: string[][],
): ResolvedPivotSort | null {
  if (!sort) return null;
  const measureIndex = measures.findIndex((candidate, index) => {
    const identity = pivotSortMeasureIdentity(measures, index);
    return identity.measureId === sort.measure.measureId &&
      identity.aggregation === sort.measure.aggregation.toUpperCase() &&
      identity.occurrence === sort.measure.occurrence;
  });
  if (measureIndex < 0) return null;
  if (sort.target.kind === "grand") {
    return {
      measureName: measures[measureIndex].name,
      measureIndex,
      ckIndex: "grand",
      dir: sort.direction,
    };
  }
  const target = sort.target;
  // Bug-12478: old version-2 keys are captions. An exact text-key match
  // cannot take precedence over a numeric/date member with that caption.
  const typed = target.keyFormat === "typed";
  const matches = columnKeys.map((key, index) => ({ key, index })).filter(({ key }) =>
    typed
      ? tupleKey(key) === tupleKey(target.columnKey)
      : key.length === target.columnKey.length && key.every((part, index) =>
          target.columnKey[index].startsWith("\u0000")
            ? part === target.columnKey[index]
            : memberCaptionText(part, { nullLabel: "\u0000", emptyLabel: "" }) === target.columnKey[index]));
  const ckIndex = matches.length === 1 ? matches[0].index : -1;
  if (ckIndex < 0) return null;
  return {
    measureName: measures[measureIndex].name,
    measureIndex,
    ckIndex,
    dir: sort.direction,
  };
}
