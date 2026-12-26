import type { PivotSort } from "../../../api/client";
import type { Dimension, Measure, MeasureFormatToken, Model, QueryRouterRequest } from "../../../api/types";
import type { ConditionalFormat, EmptyCellMode } from "./grid/PivotGrid";
import type { MeasureSel, PivotColumnMeasure } from "./measureColumns";

/** How the grid shows an answer. None of it changes the query. */
export type PivotDisplaySettings = {
  showSubtotals: boolean;
  showGrandTotals: boolean;
  emptyCellMode: EmptyCellMode;
  conditionalFormat: ConditionalFormat;
  pivotSort: PivotSort | null;
  /** Keyed by selection object, so formats follow reordering. */
  formats: Map<MeasureSel, MeasureFormatToken | null>;
};

export type ExecutedPivotQuery = {
  actionKey: string;
  scopeKey: string;
  request: QueryRouterRequest;
  personaId: string | null;
  model: Model;
  measures: PivotColumnMeasure[];
  rowDims: Dimension[];
  colDims: Dimension[];
  slicers: Slicer[];
  slicerDims: Dimension[];
};

export type CellCoord = {
  rowKey: string[];
  colKey: string[];
  rowValues: unknown[];
  colValues: unknown[];
  measureValue: unknown;
  measureValues?: Record<string, unknown>;
};

export type PivotModel = {
  columnTypes?: Record<string, string>;
  /** Primary measure carried by legacy scalar cells. */
  firstMeasureName?: string;
  // Technical dimension names (``dimension.name``). These are the keys the
  // flat result set is keyed by, so they drive data lookup and drill mapping.
  rowCols: string[];
  colCols: string[];
  // Business display names (``display_name || name``) in the same order as
  // ``rowCols``. Row-dimension headers and exports render these so users see
  // friendly labels, not internal identifiers (Bug-6285). Never use them for
  // result lookup — only for display. (There is no ``colLabels``: the column
  // axis renders member values, not the column-dimension name, so it has no
  // display-label surface.)
  rowLabels: string[];
  rowKeys: string[][];
  colKeys: string[][];
  byKey: Map<string, CellCoord>;
};

export type DrillContext = {
  measure: Measure;
  coord: CellCoord;
};

export type SlicerOp =
  | "eq"
  | "ne"
  | "gt"
  | "gte"
  | "lt"
  | "lte"
  | "in"
  | "between"
  | "like"
  | "is_null"
  | "is_not_null";

export type Slicer = {
  dimensionId: string;
  op: SlicerOp;
  values: string[];
};

export const SLICER_OP_LABELS: Record<SlicerOp, string> = {
  eq: "slicerOp.equals",
  ne: "slicerOp.notEqual",
  gt: "slicerOp.greaterThan",
  gte: "slicerOp.greaterThanOrEqual",
  lt: "slicerOp.lessThan",
  lte: "slicerOp.lessThanOrEqual",
  in: "slicerOp.in",
  between: "slicerOp.between",
  like: "slicerOp.like",
  is_null: "slicerOp.isNull",
  is_not_null: "slicerOp.isNotNull",
};

export function slicerNeedsValues(op: SlicerOp): boolean {
  return op !== "is_null" && op !== "is_not_null";
}
