/**
 * F-019-02 (Bug-8046): server-side non-additive subtotals for the web pivot.
 *
 * The client-only `computeTotals` can only SUM per-cell values, so AVG / MIN /
 * MAX / COUNT DISTINCT / calculated measures rendered as an em-dash ("—") in the
 * web pivot while XMLA re-queried each grain with the real aggregation. That
 * cross-surface disagreement is the finding.
 *
 * This module mirrors the XMLA subtotal engine: for a non-composable measure it
 * issues one supplementary GROUP BY query PER SUBTOTAL GRAIN through the SAME
 * query-router execute route the pivot uses, then folds the server-computed
 * values into the {@link TotalsModel}. There are at most a fixed number of grain
 * shapes (independent of member cardinality), so the extra work is bounded.
 *
 * Additive measures (SUM / COUNT) keep the fast client-side path. For model
 * measures, the query router resolves the measure at the requested grain.
 */
import type { Dimension, ExecuteResponse, Model } from "../../../api/types";
import type { Measure } from "../../../api/types";
import { buildPivotSql } from "./sql";
import { cellLookupKey, resultMemberKey } from "./pivot";
import type { PivotColumnMeasure } from "./measureColumns";
import type { PivotModel, Slicer } from "./types";
import { isTotalableMeasure, NOT_ADDITIVE, TOTAL_PENDING, TOTAL_FAILED, toTotalValue, type TotalsModel, type TotalValue } from "./totals";

/** A single supplementary grain query and how its rows map into the totals. */
export type GrainSpec = {
  /** Stable id for the grain shape (used to route the response back). */
  id:
    | "rowSub" // rowDim0 x all colDims  -> rowSubtotals[head][colKey]
    | "colSub" // all rowDims x colDim0  -> colSubtotals[head][rowKey]
    | "cross" // rowDim0 x colDim0       -> crossSubtotals[rh||ch]
    | "rowSubGrand" // rowDim0 only       -> rowSubtotalGrand[head]
    | "colSubGrand" // colDim0 only       -> colSubtotalGrand[head]
    | "grandRow" // all colDims only      -> grandRow[colKey]
    | "grandCol" // all rowDims only      -> grandCol[rowKey]
    | "grandGrand"; // ()                 -> grandGrand
  rowDims: Dimension[];
  colDims: Dimension[];
};

/**
 * Record Count and additive measures are totalled client-side. A model
 * measure is projected by name so the router can bind it at each grain.
 */
export function needsServerSubtotals(measure: Measure): boolean {
  const col = measure as PivotColumnMeasure;
  return !col._recordCount && !isTotalableMeasure(measure)
    && (!col._scratchpad || Boolean(measure.expression?.trim()));
}

/** Which totals the grid shows; only their grains are asked for. */
export type TotalsDisplay = {
  subtotals: boolean;
  grandTotals: boolean;
  /** Rows are ordered by the grand-total column, which is then needed even when hidden. */
  sortByGrandColumn?: boolean;
};

/**
 * The grain shapes the displayed totals need. Subtotals show on an axis with at
 * least two levels; grand totals show when any axis has a dimension. On an
 * empty axis the single implicit member's totals come from the grand grains
 * (see {@link assembleServerTotals}).
 */
export function grainSpecsFor(
  rowDims: Dimension[],
  colDims: Dimension[],
  display: TotalsDisplay = { subtotals: true, grandTotals: true },
): GrainSpec[] {
  const specs: GrainSpec[] = [];
  const rowHead = rowDims.length ? [rowDims[0]] : [];
  const colHead = colDims.length ? [colDims[0]] : [];
  const rows = rowDims.length > 0;
  const cols = colDims.length > 0;
  const rowSub = display.subtotals && rowDims.length >= 2;
  const colSub = display.subtotals && colDims.length >= 2;
  const grand = display.grandTotals && (rows || cols);

  if (rowSub && cols) specs.push({ id: "rowSub", rowDims: rowHead, colDims });
  if (colSub && rows) specs.push({ id: "colSub", rowDims, colDims: colHead });
  if (rowSub && colSub) specs.push({ id: "cross", rowDims: rowHead, colDims: colHead });
  if (rowSub && (grand || !cols)) specs.push({ id: "rowSubGrand", rowDims: rowHead, colDims: [] });
  if (rows && (grand || display.sortByGrandColumn)) specs.push({ id: "grandCol", rowDims, colDims: [] });
  if (colSub && (grand || !rows)) specs.push({ id: "colSubGrand", rowDims: [], colDims: colHead });
  if (cols && grand) specs.push({ id: "grandRow", rowDims: [], colDims });
  if (grand) specs.push({ id: "grandGrand", rowDims: [], colDims: [] });
  return specs;
}

/**
 * Build the SQL for a grain spec. Reuses {@link buildPivotSql} with the
 * server-totalled measures at the grain's dims, so one request answers every
 * such measure at that grain. The SQL preserves each column's aggregation
 * selection, including the bare measure name for the authored definition.
 */
export function buildGrainSql(
  model: Model,
  measures: PivotColumnMeasure[],
  spec: GrainSpec,
  slicers: Slicer[],
  slicerDims: Dimension[],
): string {
  return buildPivotSql(
    model,
    measures,
    spec.rowDims,
    spec.colDims,
    slicers,
    slicerDims,
  );
}

/**
 * The router's typed answer that a measure has no value at a grain: a time
 * comparison whose rows would each span several periods (for example Month
 * without Year), or that has no date at all. The router owns that rule; the
 * pivot marks only that grain's totals unavailable and keeps the others.
 */
export function isUndefinedAtGrain(err: unknown): boolean {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return !!detail && typeof detail === "object"
    && (detail as Record<string, unknown>).error_type === "measure_undefined_at_grain";
}

/**
 * The most supplementary total requests one pivot run has outstanding at once,
 * the per-measure requests that isolate a measure's refusal included.
 */
export const TOTALS_REQUEST_LIMIT = 4;

/**
 * Runs tasks with at most ``limit`` in progress; the rest wait in order. A
 * waiting task whose run has been cancelled (``cancelled`` returns true when
 * its turn comes) is dropped without running and resolves to undefined.
 */
export function createRequestLimiter(limit: number) {
  let running = 0;
  const waiting: (() => void)[] = [];
  const release = () => {
    const next = waiting.shift();
    if (next) next();
    else running -= 1;
  };
  return async function run<T>(cancelled: () => boolean, task: () => Promise<T>): Promise<T | undefined> {
    if (running < limit) running += 1;
    else await new Promise<void>(resolve => waiting.push(resolve));
    try {
      return cancelled() ? undefined : await task();
    } finally {
      release();
    }
  };
}

export type GrainAnswer = ExecuteResponse | typeof NOT_ADDITIVE | typeof TOTAL_FAILED;

/** Only a successful grain can supply empty cells. */
export function assembleServerTotals(
  pivot: PivotModel,
  measure: PivotColumnMeasure,
  answers: ReadonlyMap<GrainSpec["id"], GrainAnswer> = new Map(),
): TotalsModel {
  function initialValue(grain: GrainSpec["id"]): TotalValue {
    const answer = answers.get(grain);
    return typeof answer === "object" ? null : answer ?? TOTAL_PENDING;
  }

  function rows(grain: GrainSpec["id"]) {
    const answer = answers.get(grain);
    return typeof answer === "object" ? answer.rows as Record<string, unknown>[] : [];
  }

  function key(grain: GrainSpec["id"], row: Record<string, unknown>, column: string) {
    const answer = answers.get(grain);
    return resultMemberKey(row[column], typeof answer === "object" ? answer.column_types?.[column] : undefined);
  }

  const { rowKeys, colKeys, rowCols, colCols } = pivot;
  const alias = measure._alias;

  const rowHeads: string[] = [];
  for (const rk of rowKeys) {
    const h = rk[0] ?? "";
    if (!rowHeads.includes(h)) rowHeads.push(h);
  }
  const colHeads: string[] = [];
  for (const ck of colKeys) {
    const h = ck[0] ?? "";
    if (!colHeads.includes(h)) colHeads.push(h);
  }

  const colIndex = new Map<string, number>();
  colKeys.forEach((ck, i) => colIndex.set(cellLookupKey([], ck), i));
  const rowIndex = new Map<string, number>();
  rowKeys.forEach((rk, i) => rowIndex.set(cellLookupKey(rk, []), i));

  // Seed each slot from the state of the grain that owns it.
  const rowSubtotals = new Map<string, TotalValue[]>();
  const colSubtotals = new Map<string, TotalValue[]>();
  const crossSubtotals = new Map<string, TotalValue>();
  const rowSubtotalGrand = new Map<string, TotalValue>();
  const colSubtotalGrand = new Map<string, TotalValue>();
  for (const h of rowHeads) {
    rowSubtotals.set(h, colKeys.map(() => initialValue("rowSub")));
    rowSubtotalGrand.set(h, initialValue("rowSubGrand"));
  }
  for (const h of colHeads) {
    colSubtotals.set(h, rowKeys.map(() => initialValue("colSub")));
    colSubtotalGrand.set(h, initialValue("colSubGrand"));
  }
  for (const rh of rowHeads) {
    for (const ch of colHeads) crossSubtotals.set(cellLookupKey([rh], [ch]), initialValue("cross"));
  }
  const grandRow: TotalValue[] = colKeys.map(() => initialValue("grandRow"));
  const grandCol: TotalValue[] = rowKeys.map(() => initialValue("grandCol"));

  const rowCol0 = rowCols[0];
  const colCol0 = colCols[0];

  for (const r of rows("rowSub")) {
    const head = key("rowSub", r, rowCol0);
    const ck = colCols.map((c) => key("rowSub", r, c));
    const ci = colIndex.get(cellLookupKey([], ck));
    const arr = rowSubtotals.get(head);
    if (arr && ci !== undefined) arr[ci] = toTotalValue(r[alias]);
  }
  for (const r of rows("colSub")) {
    const head = key("colSub", r, colCol0);
    const rk = rowCols.map((c) => key("colSub", r, c));
    const ri = rowIndex.get(cellLookupKey(rk, []));
    const arr = colSubtotals.get(head);
    if (arr && ri !== undefined) arr[ri] = toTotalValue(r[alias]);
  }
  for (const r of rows("cross")) {
    const rh = key("cross", r, rowCol0);
    const ch = key("cross", r, colCol0);
    if (crossSubtotals.has(cellLookupKey([rh], [ch]))) {
      crossSubtotals.set(cellLookupKey([rh], [ch]), toTotalValue(r[alias]));
    }
  }
  for (const r of rows("rowSubGrand")) {
    const head = key("rowSubGrand", r, rowCol0);
    if (rowSubtotalGrand.has(head)) {
      rowSubtotalGrand.set(head, toTotalValue(r[alias]));
    }
  }
  for (const r of rows("colSubGrand")) {
    const head = key("colSubGrand", r, colCol0);
    if (colSubtotalGrand.has(head)) {
      colSubtotalGrand.set(head, toTotalValue(r[alias]));
    }
  }
  for (const r of rows("grandRow")) {
    const ck = colCols.map((c) => key("grandRow", r, c));
    const ci = colIndex.get(cellLookupKey([], ck));
    if (ci !== undefined) grandRow[ci] = toTotalValue(r[alias]);
  }
  for (const r of rows("grandCol")) {
    const rk = rowCols.map((c) => key("grandCol", r, c));
    const ri = rowIndex.get(cellLookupKey(rk, []));
    if (ri !== undefined) grandCol[ri] = toTotalValue(r[alias]);
  }
  const grand = rows("grandGrand")[0];
  const grandGrand = grand ? toTotalValue(grand[alias]) : initialValue("grandGrand");
  // The empty axis has a single implicit member. Its totals use the same
  // grain as the corresponding grand totals, including outer-level subtotals.
  if (colCols.length === 0 && grandRow.length === 1) {
    grandRow[0] = grandGrand;
    for (const [head, values] of rowSubtotals) values[0] = rowSubtotalGrand.get(head) ?? null;
  }
  if (rowCols.length === 0 && grandCol.length === 1) {
    grandCol[0] = grandGrand;
    for (const [head, values] of colSubtotals) values[0] = colSubtotalGrand.get(head) ?? null;
  }

  return {
    rowSubtotals,
    colSubtotals,
    grandRow,
    grandCol,
    grandGrand,
    crossSubtotals,
    rowSubtotalGrand,
    colSubtotalGrand,
    summedInBrowser: false,
  };
}
