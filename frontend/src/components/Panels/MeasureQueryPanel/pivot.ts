import type {
  Dimension,
  ExecuteResponse,
  FieldCompatibilityIssue,
  FieldCompatibilityResponse,
  Measure,
} from "../../../api/types";
import { isNumericType } from "@tessallite/shared-ui/utils/dataType";
import { compareExactDecimal, parseExactDecimal } from "../../../utils/exactDecimal";
import type { MeasureSel } from "./measureColumns";
import type { CellCoord, PivotModel, Slicer } from "./types";

export function renderDimValue(value: unknown, nullLabel = "(null)"): string {
  if (value === null || value === undefined) return nullLabel;
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (value instanceof Date) return value.toISOString();
  return JSON.stringify(value);
}

// Bug-12113 / F6: identity includes type. Keep text keys compatible with
// saved sort targets and escape the reserved prefix so text cannot forge a tag.
const NULL_MEMBER_KEY = "\u0000";

export function memberKey(value: unknown): string {
  if (value === null || value === undefined) return NULL_MEMBER_KEY;
  const text = renderDimValue(value);
  if (typeof value === "string") {
    return text.startsWith(NULL_MEMBER_KEY) ? NULL_MEMBER_KEY + text : text;
  }
  const type = value instanceof Date ? "date" : typeof value;
  return `${NULL_MEMBER_KEY}${type}:${text}`;
}

function isLargeIntegerMember(value: unknown, dataType: string | undefined): value is string {
  return typeof value === "string" && typeof dataType === "string" && isNumericType(dataType)
    && /^-?(?:0|[1-9]\d*)$/.test(value) && !Number.isSafeInteger(Number(value));
}

export function resultMemberKey(value: unknown, dataType: string | undefined): string {
  return isLargeIntegerMember(value, dataType)
    ? `${NULL_MEMBER_KEY}number:${value}`
    : memberKey(value);
}

export type MemberLabels = { nullLabel: string; emptyLabel: string };

export type MemberCaption = { text: string; placeholder: boolean };

/** Decode the existing key without losing the type hidden by its caption. */
export function memberIdentity(key: string): { type: string; value: string | null } {
  if (key === NULL_MEMBER_KEY) return { type: "null", value: null };
  if (key.startsWith(NULL_MEMBER_KEY + NULL_MEMBER_KEY)) return { type: "string", value: key.slice(1) };
  if (!key.startsWith(NULL_MEMBER_KEY)) return { type: "string", value: key };
  const separator = key.indexOf(":");
  return { type: key.slice(1, separator), value: key.slice(separator + 1) };
}

// Owner decision D1 (questions_null-member-identity.md): NULL and empty text
// show a localized placeholder in italics; a literal value shows as written.
export function memberCaption(key: string, labels: MemberLabels): MemberCaption {
  if (key === NULL_MEMBER_KEY) return { text: labels.nullLabel, placeholder: true };
  if (key === "") return { text: labels.emptyLabel, placeholder: true };
  const text = memberIdentity(key).value ?? labels.nullLabel;
  return { text, placeholder: false };
}

export function memberCaptionText(key: string, labels: MemberLabels): string {
  return memberCaption(key, labels).text;
}

// F-019-07: a collision-free composite key. The previous ``parts.join("")``
// merged distinct tuples whose elements concatenated ambiguously (e.g.
// ["ab","c"] and ["a","bc"] both became "abc"), silently overwriting a cell
// and understating totals. JSON.stringify is unambiguous for any string
// content, including values that themselves contain the old "||" separator.
function keyJoin(parts: string[]): string {
  return JSON.stringify(parts);
}

// Identify the query a result answers, independently of the editable setup.
export function pivotQueryKey(
  scopeKey: string,
  measures: MeasureSel[],
  rowDimIds: string[],
  colDimIds: string[],
  slicers: Slicer[],
  forceLive: boolean,
): string {
  return JSON.stringify([scopeKey, measures, rowDimIds, colDimIds, slicers, forceLive]);
}

// F-019-13 / Bug-12113: default member order over the raw values. Numbers
// compare numerically, text compares as text (empty text first), and NULL
// sorts last, as PostgreSQL orders ascending (constitution 1.12).
function compareMembers(a: unknown, b: unknown, dataType: string | undefined): number {
  const aNull = a === null || a === undefined;
  const bNull = b === null || b === undefined;
  if (aNull || bNull) return aNull === bNull ? 0 : aNull ? 1 : -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (isLargeIntegerMember(a, dataType) || isLargeIntegerMember(b, dataType)) {
    const left = parseExactDecimal(String(a));
    const right = parseExactDecimal(String(b));
    if (left && right) return compareExactDecimal(left, right);
  }
  const ta = renderDimValue(a);
  const tb = renderDimValue(b);
  return ta < tb ? -1 : ta > tb ? 1 : 0;
}

function compareTuples(a: unknown[], b: unknown[], types: (string | undefined)[]): number {
  const n = Math.min(a.length, b.length);
  for (let i = 0; i < n; i++) {
    const c = compareMembers(a[i], b[i], types[i]);
    if (c !== 0) return c;
  }
  return a.length - b.length;
}

/**
 * Pivot a flat result set into a row×col grid.
 *
 * Keys are ordered tuples of member keys (one element per selected row/col
 * dim, see ``memberKey``), in the default member order (``compareMembers``).
 * Duplicate-dimension selection between rows and cols is already guarded in the SQL synthesiser; pivot assumes the flat rows
 * contain every selected dim column exactly once.
 */
export function computePivot(
  response: ExecuteResponse,
  measure: Measure,
  rowDims: Dimension[],
  colDims: Dimension[],
  extraMeasures: Measure[] = [],
): PivotModel {
  const rowCols = rowDims.map((d) => d.name);
  const colCols = colDims.map((d) => d.name);
  const rowTypes = rowCols.map((col) => response.column_types?.[col]);
  const colTypes = colCols.map((col) => response.column_types?.[col]);
  // Bug-6285: keep the business display names for the row-dimension headers
  // alongside the technical names so headers/exports can show friendly labels
  // while lookups stay keyed by name. (The column axis renders member values,
  // not the column-dimension name, so it needs no display-label array.)
  const rowLabels = rowDims.map((d) => d.display_name || d.name);
  const measureCol = measure.name;
  const allMeasureNames = [measure.name, ...extraMeasures.map((m) => m.name)];

  const rowTupleByKey = new Map<string, string[]>();
  const colTupleByKey = new Map<string, string[]>();
  // F-019-13: keep the raw value tuples for the default member order.
  const rowRawByKey = new Map<string, unknown[]>();
  const colRawByKey = new Map<string, unknown[]>();
  const byKey = new Map<string, CellCoord>();

  for (const r of response.rows) {
    const rec = r as Record<string, unknown>;
    const rowValues = rowCols.map((c) => rec[c]);
    const colValues = colCols.map((c) => rec[c]);
    const rowKey = rowValues.map((value, i) => resultMemberKey(value, rowTypes[i]));
    const colKey = colValues.map((value, i) => resultMemberKey(value, colTypes[i]));
    const rk = keyJoin(rowKey);
    const ck = keyJoin(colKey);
    if (rowCols.length > 0) {
      rowTupleByKey.set(rk, rowKey);
      rowRawByKey.set(rk, rowValues);
    }
    if (colCols.length > 0) {
      colTupleByKey.set(ck, colKey);
      colRawByKey.set(ck, colValues);
    }
    const measureValues: Record<string, unknown> = {};
    for (const mn of allMeasureNames) {
      measureValues[mn] = rec[mn];
    }
    byKey.set(`${rk}||${ck}`, {
      rowKey,
      colKey,
      rowValues,
      colValues,
      measureValue: rec[measureCol],
      measureValues,
    });
  }

  const rowKeys = rowCols.length
    ? Array.from(rowTupleByKey.values()).sort((a, b) =>
        compareTuples(rowRawByKey.get(keyJoin(a)) ?? a, rowRawByKey.get(keyJoin(b)) ?? b, rowTypes),
      )
    : [[] as string[]];
  const colKeys = colCols.length
    ? Array.from(colTupleByKey.values()).sort((a, b) =>
        compareTuples(colRawByKey.get(keyJoin(a)) ?? a, colRawByKey.get(keyJoin(b)) ?? b, colTypes),
      )
    : [[] as string[]];

  return { columnTypes: response.column_types, firstMeasureName: measure.name, rowCols, colCols, rowLabels, rowKeys, colKeys, byKey };
}

/** A mapped NULL is a real value; the legacy scalar belongs only to the primary measure. */
export function cellMeasureValue(
  cell: CellCoord | undefined,
  measureName: string,
  firstMeasureName: string | undefined,
): unknown {
  if (!cell) return undefined;
  if (cell.measureValues) {
    return Object.prototype.hasOwnProperty.call(cell.measureValues, measureName)
      ? cell.measureValues[measureName]
      : undefined;
  }
  return measureName === firstMeasureName ? cell.measureValue : undefined;
}

export function cellLookupKey(rowKey: string[], colKey: string[]): string {
  return `${keyJoin(rowKey)}||${keyJoin(colKey)}`;
}

const SECURITY_REASON_CODES = new Set([
  "HIDDEN_FIELD_UNAVAILABLE",
  "UNKNOWN_FIELD",
]);

function isBlockingCompatibilityIssue(issue: FieldCompatibilityIssue): boolean {
  return issue.severity !== "warning" && issue.code !== "AMBIGUOUS_JOIN_PATH";
}

export type PivotCompatibilityAction =
  | "keep_common_dimensions"
  | "split_pivot"
  | "remove_incompatible_dimensions";

export type PivotCompatibilityIssue = FieldCompatibilityIssue & {
  dimensionName?: string;
  measureName?: string;
  location: "row" | "column" | "slicer";
};

export type PivotCompatibilityConflict = {
  measureId: string;
  measureName: string;
  incompatibleDimensionIds: string[];
  incompatibleDimensionNames: string[];
  compatibleDimensionNames: string[];
};

export type PivotCompatibilityEvaluation = {
  status: "neutral" | "compatible" | "incompatible";
  selectedIssues: PivotCompatibilityIssue[];
  disabledDimensionReasons: Record<string, string>;
  commonDimensionIds: string[];
  commonDimensionNames: string[];
  conflictsByMeasure: PivotCompatibilityConflict[];
  noCommonDimensions: boolean;
  actions: Record<PivotCompatibilityAction, boolean>;
  incompatibleDimensionIds: string[];
  hasVerifiedIncompatibilities: boolean;
};

export function evaluatePivotCompatibility({
  measureIds,
  rowDimIds,
  colDimIds,
  slicers,
  dimensions,
  matrix,
}: {
  measureIds: string[];
  rowDimIds: string[];
  colDimIds: string[];
  slicers: Slicer[];
  dimensions: Dimension[];
  matrix: FieldCompatibilityResponse | null | undefined;
}): PivotCompatibilityEvaluation {
  const selectedMeasureIds = [...new Set(measureIds.filter(Boolean))];
  if (selectedMeasureIds.length === 0 || !matrix) {
    return neutralPivotCompatibility();
  }

  const dimensionsById = new Map(dimensions.map((d) => [d.id, d]));
  const selectedDimensionLocations = new Map<string, "row" | "column" | "slicer">();
  for (const id of rowDimIds) selectedDimensionLocations.set(id, "row");
  for (const id of colDimIds) {
    if (!selectedDimensionLocations.has(id)) selectedDimensionLocations.set(id, "column");
  }
  for (const slicer of slicers) {
    if (!selectedDimensionLocations.has(slicer.dimensionId)) {
      selectedDimensionLocations.set(slicer.dimensionId, "slicer");
    }
  }

  const disabledDimensionReasons: Record<string, string> = {};
  const selectedIssues: PivotCompatibilityIssue[] = [];
  const incompatibleDimensionIds = new Set<string>();

  for (const measureId of selectedMeasureIds) {
    const measureEntry = matrix.measures[measureId];
    if (!measureEntry) continue;
    for (const [dimensionId, issue] of Object.entries(measureEntry.incompatible_dimensions)) {
      if (isBlockingCompatibilityIssue(issue)) {
        const reason = disabledDimensionReasons[dimensionId];
        disabledDimensionReasons[dimensionId] = reason ? `${reason}\n${issue.message}` : issue.message;
      }

      const location = selectedDimensionLocations.get(dimensionId);
      if (!location) continue;
      if (isBlockingCompatibilityIssue(issue)) {
        incompatibleDimensionIds.add(dimensionId);
      }
      selectedIssues.push({
        ...issue,
        measureName: measureEntry.name ?? undefined,
        dimensionName: securitySafeDimensionName(issue, dimensionsById.get(dimensionId)),
        location,
      });
    }
  }

  const selectedMeasureEntries = selectedMeasureIds
    .map((measureId) => matrix.measures[measureId])
    .filter((entry): entry is NonNullable<typeof entry> => Boolean(entry));

  const commonDimensionIds =
    selectedMeasureIds.length > 1 && matrix.multi_measure
      ? matrix.multi_measure.common_dimension_ids
      : intersectCompatibleDimensionIds(selectedMeasureEntries);

  const commonDimensionNames =
    selectedMeasureIds.length > 1 && matrix.multi_measure
      ? matrix.multi_measure.common_dimension_names
      : selectedMeasureEntries[0]?.compatible_dimension_ids
          .map((dimensionId) => dimensionsById.get(dimensionId)?.display_name)
          .filter((name): name is string => Boolean(name)) ?? [];

  const conflictsByMeasure = buildConflictsByMeasure(
    selectedMeasureIds,
    selectedDimensionLocations,
    dimensionsById,
    matrix,
  );

  const hasVerifiedIncompatibilities = selectedIssues.some(isBlockingCompatibilityIssue);
  const isMultiMeasure = selectedMeasureIds.length > 1;

  return {
    status: hasVerifiedIncompatibilities ? "incompatible" : "compatible",
    selectedIssues,
    disabledDimensionReasons,
    commonDimensionIds,
    commonDimensionNames,
    conflictsByMeasure,
    noCommonDimensions: isMultiMeasure && commonDimensionIds.length === 0,
    actions: {
      keep_common_dimensions: isMultiMeasure && commonDimensionIds.length > 0,
      split_pivot: isMultiMeasure,
      remove_incompatible_dimensions: hasVerifiedIncompatibilities,
    },
    incompatibleDimensionIds: [...incompatibleDimensionIds],
    hasVerifiedIncompatibilities,
  };
}

function neutralPivotCompatibility(): PivotCompatibilityEvaluation {
  return {
    status: "neutral",
    selectedIssues: [],
    disabledDimensionReasons: {},
    commonDimensionIds: [],
    commonDimensionNames: [],
    conflictsByMeasure: [],
    noCommonDimensions: false,
    actions: {
      keep_common_dimensions: false,
      split_pivot: false,
      remove_incompatible_dimensions: false,
    },
    incompatibleDimensionIds: [],
    hasVerifiedIncompatibilities: false,
  };
}

function intersectCompatibleDimensionIds(
  measureEntries: Array<{ compatible_dimension_ids: string[] }>,
): string[] {
  if (measureEntries.length === 0) return [];
  const [first, ...rest] = measureEntries;
  return first.compatible_dimension_ids.filter((dimensionId) =>
    rest.every((entry) => entry.compatible_dimension_ids.includes(dimensionId)),
  );
}

function buildConflictsByMeasure(
  measureIds: string[],
  selectedDimensionLocations: Map<string, "row" | "column" | "slicer">,
  dimensionsById: Map<string, Dimension>,
  matrix: FieldCompatibilityResponse,
): PivotCompatibilityConflict[] {
  const out: PivotCompatibilityConflict[] = [];
  for (const measureId of measureIds) {
    const measureEntry = matrix.measures[measureId];
    if (!measureEntry) continue;
    const incompatibleDimensionIds: string[] = [];
    const incompatibleDimensionNames: string[] = [];
    for (const [dimensionId, issue] of Object.entries(measureEntry.incompatible_dimensions)) {
      if (!selectedDimensionLocations.has(dimensionId)) continue;
      if (!isBlockingCompatibilityIssue(issue)) continue;
      const name = securitySafeDimensionName(issue, dimensionsById.get(dimensionId));
      if (!name) continue;
      incompatibleDimensionIds.push(dimensionId);
      incompatibleDimensionNames.push(name);
    }
    if (incompatibleDimensionIds.length === 0) continue;
    out.push({
      measureId,
      measureName: measureEntry.name ?? measureId,
      incompatibleDimensionIds,
      incompatibleDimensionNames,
      compatibleDimensionNames: compatibleNamesFromIssues(measureEntry.incompatible_dimensions),
    });
  }
  return out;
}

function securitySafeDimensionName(
  issue: FieldCompatibilityIssue,
  dimension: Dimension | undefined,
): string | undefined {
  if (SECURITY_REASON_CODES.has(issue.code)) return undefined;
  return dimension?.display_name || dimension?.name;
}

function compatibleNamesFromIssues(
  issues: Record<string, FieldCompatibilityIssue>,
): string[] {
  const names: string[] = [];
  const seen = new Set<string>();
  for (const issue of Object.values(issues)) {
    for (const name of issue.compatible_dimension_names) {
      if (!seen.has(name)) {
        seen.add(name);
        names.push(name);
      }
    }
  }
  return names;
}
