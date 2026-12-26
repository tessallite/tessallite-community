import type { ChartMember, ResultColumnRoles } from "../types/turn";
import { decimalText, isNumericType } from "./dataType";
import { tableCellValue } from "./spreadsheetLiteral";

export interface ArtifactNumericMetadata {
  column_types?: Record<string, string>;
  decimal_columns?: readonly string[];
}

/**
 * Column names of a result in the governed order. Saved rows come back from
 * the database with their keys in another order, so the declared order wins
 * whenever it names exactly the row's columns.
 */
export function resultColumnNames(
  row: Record<string, unknown> | undefined, declared?: readonly string[] | null,
): string[] {
  const keys = Object.keys(row ?? {});
  const named = new Set(declared);
  return declared?.length === keys.length && keys.every((key) => named.has(key)) ? [...declared] : keys;
}

export function isNumericArtifactColumn(column: string, metadata?: ArtifactNumericMetadata | null): boolean {
  const declaredType = tableCellValue(metadata?.column_types, column);
  return metadata?.decimal_columns?.includes(column) === true ||
    (typeof declaredType === "string" && isNumericType(declaredType));
}

/** Numeric projection for plotting charts. Value displays use the returned value directly. */
export function artifactNumber(
  value: unknown, column: string, metadata?: ArtifactNumericMetadata | null,
): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value !== "string" || !isNumericArtifactColumn(column, metadata)) {
    return null;
  }
  const decimal = decimalText(value);
  if (decimal === null) return null;
  const parsed = Number(decimal);
  if (!Number.isFinite(parsed) || (parsed === 0 && /[1-9]/.test(decimal.split(/[eE]/, 1)[0]!))) return null;
  return parsed;
}

function hasNumericValue(
  rows: Record<string, unknown>[], column: string, metadata?: ArtifactNumericMetadata | null,
): boolean {
  return rows.some((row) => artifactNumber(tableCellValue(row, column), column, metadata) !== null);
}

export function numericArtifactColumns(
  rows: Record<string, unknown>[],
  columns: string[],
  metadata?: ArtifactNumericMetadata | null,
): string[] {
  return columns.filter((column) => hasNumericValue(rows, column, metadata));
}

export function firstNumericArtifactColumn(
  rows: Record<string, unknown>[],
  columns: string[],
  metadata?: ArtifactNumericMetadata | null,
): string | undefined {
  return columns.find((column) => hasNumericValue(rows, column, metadata));
}

export function artifactDisplayValue(value: unknown, display?: string): string {
  return value == null ? "—" : display ?? String(value);
}

export function artifactLabel(value: unknown): string {
  return String(value ?? "");
}

export function hasCompletePieWeights(values: readonly (number | null)[]): values is readonly number[] {
  if (!values.every((value): value is number => value !== null && Number.isFinite(value) && value >= 0)) return false;
  const total = values.reduce((sum, value) => sum + value, 0);
  return Number.isFinite(total) && total > 0;
}

export function isLongStackedArtifact(columns: string[], binding?: Record<string, string>): boolean {
  return columns.length >= 3 && (
    !binding || Object.keys(binding).length === 0 || binding.series === columns[1]
  );
}

interface MemberCaption {
  key: string;
  label: string;
  /** Caption used only when distinct members share the ordinary caption. */
  detailed: string;
}

/** Give distinct member identities distinct captions; equal keys keep one caption. */
function distinctMemberCaptions(entries: readonly MemberCaption[]): ChartMember[] {
  const keysByLabel = new Map<string, string>();
  const ambiguous = new Set<string>();
  for (const { key, label } of entries) {
    if (!keysByLabel.has(label)) keysByLabel.set(label, key);
    else if (keysByLabel.get(label) !== key) ambiguous.add(label);
  }

  for (const label of ambiguous) keysByLabel.delete(label);
  const assigned = new Map<string, string>();
  return entries.map(({ key, label, detailed }) => {
    if (!ambiguous.has(label)) return { key, label };
    const existing = assigned.get(key);
    if (existing !== undefined) return { key, label: existing };
    let distinct = detailed;
    for (let n = 2; keysByLabel.has(distinct); n += 1) {
      distinct = `${detailed} [${n}]`;
    }
    keysByLabel.set(distinct, key);
    assigned.set(key, distinct);
    return { key, label: distinct };
  });
}

/** Label charts from older payloads that contain only raw values. */
export function chartMembers(tuples: readonly (readonly unknown[])[]): ChartMember[] {
  return distinctMemberCaptions(tuples.map((tuple) => {
    const typed = tuple.map((value) => value instanceof Date
      ? ["date", value.toJSON()]
      : [typeof value, value]);
    const label = tuple.map((value) => {
      if (value === undefined) return artifactDisplayValue(value);
      if (value === null) return "NULL";
      if (value === "") return '""';
      if (value instanceof Date) return value.toJSON() ?? String(value);
      return String(value);
    }).join(" - ");
    // Quote text and show tuple boundaries when captions alone are ambiguous.
    const detailed = tuple.length > 1
      ? JSON.stringify(tuple)
      : typeof tuple[0] === "string" ? JSON.stringify(tuple[0]) : label;
    return { key: JSON.stringify(typed), label, detailed };
  }));
}

export type ArtifactChartMembers = Record<string, ChartMember[]>;

export function artifactColumnMembers(
  rows: Record<string, unknown>[],
  column: string,
  membersByColumn?: ArtifactChartMembers,
): ChartMember[] {
  const members = tableCellValue(membersByColumn, column);
  if (Array.isArray(members) && members.length === rows.length) return members;
  return chartMembers(rows.map((row) => [tableCellValue(row, column)]));
}

export interface ArtifactSeriesGroup {
  value: unknown;
  label: string;
  rowIndexes: Map<string, number>;
}

export interface ArtifactSeriesGrouping {
  series: ChartMember[];
  categories: ArtifactSeriesGroup[];
}

export interface GroupArtifactSeriesOptions {
  /** Full governed rows (aligned 1:1 with chart rows) for disambiguating extra dimensions. */
  tableRows?: Record<string, unknown>[];
  /** Governed column roles from the query result contract. */
  columnRoles?: ResultColumnRoles;
}

function combineMemberColumns(memberLists: readonly (readonly ChartMember[])[]): ChartMember[] {
  const count = memberLists[0]?.length ?? 0;
  const entries: MemberCaption[] = [];
  for (let index = 0; index < count; index += 1) {
    const parts = memberLists.map((list) => list[index]!);
    const labels = parts.map(({ label }) => label);
    entries.push({
      key: JSON.stringify(["tuple", parts.map(({ key }) => key)]),
      label: labels.join(" - "),
      detailed: JSON.stringify(labels),
    });
  }
  return distinctMemberCaptions(entries);
}

function tryGroupArtifactSeries(
  rows: Record<string, unknown>[],
  categoryColumn: string,
  categories: readonly ChartMember[],
  series: readonly ChartMember[],
): ArtifactSeriesGrouping | null {
  const seriesByKey = new Map<string, string>();
  const byCategory = new Map<string, ArtifactSeriesGroup>();
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index]!;
    const category = categories[index]!;
    const member = series[index]!;
    seriesByKey.set(member.key, member.label);
    const group = byCategory.get(category.key) ?? {
      value: tableCellValue(row, categoryColumn), label: category.label, rowIndexes: new Map(),
    };
    if (group.rowIndexes.has(member.key)) {
      return null;
    }
    group.rowIndexes.set(member.key, index);
    byCategory.set(category.key, group);
  }
  return {
    series: Array.from(seriesByKey, ([key, label]) => ({ key, label })),
    categories: [...byCategory.values()],
  };
}

/**
 * Group long-form chart rows into a category-by-series matrix without overwriting
 * or merging values. When multiple rows share a (category, series) pair, preserve
 * the full returned member identity using confirmed governed dimension columns if
 * available; otherwise return null so callers fall back to the governed result table.
 */
export function groupArtifactSeries(
  rows: Record<string, unknown>[],
  categoryColumn: string,
  seriesColumn: string,
  membersByColumn?: ArtifactChartMembers,
  options?: GroupArtifactSeriesOptions,
): ArtifactSeriesGrouping | null {
  const categories = artifactColumnMembers(rows, categoryColumn, membersByColumn);
  const series = artifactColumnMembers(rows, seriesColumn, membersByColumn);
  const direct = tryGroupArtifactSeries(rows, categoryColumn, categories, series);
  if (direct !== null) return direct;

  const sourceRows = options?.tableRows?.length === rows.length ? options.tableRows : rows;
  const extraMemberLists: ChartMember[][] = [];
  if (options?.columnRoles) {
    for (const column of Object.keys(options.columnRoles)) {
      if (column === categoryColumn || column === seriesColumn) continue;
      if (tableCellValue(options.columnRoles, column) !== "dimension") continue;
      const known = tableCellValue(membersByColumn, column);
      if (Array.isArray(known) && known.length === rows.length) {
        extraMemberLists.push(known);
      } else if (sourceRows.some((row) => Object.prototype.hasOwnProperty.call(row, column))) {
        extraMemberLists.push(artifactColumnMembers(sourceRows, column, membersByColumn));
      }
    }
  } else if (membersByColumn) {
    for (const column of Object.keys(membersByColumn)) {
      if (column === categoryColumn || column === seriesColumn) continue;
      const known = tableCellValue(membersByColumn, column);
      if (Array.isArray(known) && known.length === rows.length) {
        extraMemberLists.push(known);
      }
    }
  }
  if (extraMemberLists.length === 0) return null;

  const fullSeries = combineMemberColumns([series, ...extraMemberLists]);
  return tryGroupArtifactSeries(rows, categoryColumn, categories, fullSeries);
}
