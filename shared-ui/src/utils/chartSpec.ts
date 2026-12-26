import type { ChartMember, ResultColumnRoles } from "../types/turn";
import { artifactNumber, chartMembers, hasCompletePieWeights, type ArtifactNumericMetadata } from "./artifactValues";
import { isDateAnchorType } from "./dataType";
import { tableCellValue } from "./spreadsheetLiteral";

export interface AutoChartMetadata extends ArtifactNumericMetadata {
  column_roles?: ResultColumnRoles;
}

export function hasCompleteAutoChartRoles(
  columns: string[],
  roles?: ResultColumnRoles,
): roles is ResultColumnRoles {
  return roles != null && columns.every((column) => {
    const role = tableCellValue(roles, column);
    return role === "dimension" || role === "measure";
  });
}

export type AutoChartKind = "bar" | "hbar" | "line" | "pie" | "metric";

export interface AutoChartSeries {
  name: string;
  values: (number | null)[];
  returnedValues: unknown[];
  displayValues?: (string | undefined)[];
}

export interface AutoChartSpec {
  kind: AutoChartKind;
  dimension: string;
  labels: string[];
  series: AutoChartSeries[];
  truncated?: { shown: number; total: number };
  omittedMeasures?: boolean;
}

const MAX_POINTS = 80;

// Bug-7385: chartSpec is a pure, i18n-free builder (shared-ui has no
// translation dependency of its own — see the package README). These
// sentinels let the renderer, which does have a `t()`, localize the
// dimension/label/series-name text instead of it being baked in here.
export const ROW_DIMENSION = "__row";
export const MEASURES_DIMENSION = "__measures";
export const VALUE_SERIES_NAME = "__value";

export function buildAutoChartSpec(
  rows: Record<string, unknown>[],
  maxPoints = MAX_POINTS,
  metadata?: AutoChartMetadata | null,
  displayRows?: Record<string, string>[],
  sampleMembers?: ChartMember[],
): AutoChartSpec | null {
  if (rows.length === 0) return null;

  const columns = Object.keys(rows[0] ?? {});
  const roles = metadata?.column_roles;
  if (!hasCompleteAutoChartRoles(columns, roles)) return null;
  const measureColumns = columns.filter((column) => roles[column] === "measure");
  if (measureColumns.length === 0) return null;

  const alignedDisplayRows = displayRows?.length === rows.length ? displayRows : undefined;
  const dimensionColumns = columns.filter((column) => roles[column] === "dimension");
  if (rows.length === 1 && dimensionColumns.length === 0) {
    return buildSingleRowSpec(rows[0]!, measureColumns, metadata, alignedDisplayRows?.[0]);
  }

  const dimension = dimensionColumns[0] ?? ROW_DIMENSION;
  const compactRows = rows.slice(0, maxPoints);
  if (compactRows.length === 0) return null;

  const members = dimensionColumns.length && sampleMembers?.length === rows.length
    ? sampleMembers.slice(0, compactRows.length)
    : chartMembers(compactRows.map((row, index) =>
        dimensionColumns.length ? dimensionColumns.map((column) => tableCellValue(row, column)) : [index + 1],
      ));
  const labels = members.map(({ label }) => label);
  const dimensionType = tableCellValue(metadata?.column_types, dimension);
  const temporal = dimensionColumns.length === 1
    && typeof dimensionType === "string"
    && !dimensionType.trim().endsWith("[]")
    && isDateAnchorType(dimensionType)
    && compactRows.every((row) => tableCellValue(row, dimension) != null);
  const usableSeries = measureColumns
    .map((col) => {
      const returnedValues = compactRows.map((row) => tableCellValue(row, col));
      return {
        name: prettifyName(col),
        values: returnedValues.map((value) => artifactNumber(value, col, metadata)),
        returnedValues,
        ...(alignedDisplayRows && {
          displayValues: compactRows.map((_, index) => tableCellValue(alignedDisplayRows[index], col)),
        }),
      };
    })
    .filter((series) =>
      series.values.some((value) => value !== null),
    )
    .slice(0, 4);

  if (usableSeries.length === 0) return null;

  const truncated =
    rows.length > compactRows.length
      ? { shown: compactRows.length, total: rows.length }
      : undefined;

  return {
    kind: chooseChartKind(labels, temporal, usableSeries),
    dimension,
    labels,
    series: usableSeries,
    ...(truncated ? { truncated } : {}),
    ...(usableSeries.length < measureColumns.length ? { omittedMeasures: true } : {}),
  };
}

function buildSingleRowSpec(
  row: Record<string, unknown>,
  numericColumns: string[],
  metadata?: ArtifactNumericMetadata | null,
  displayRow?: Record<string, string>,
): AutoChartSpec | null {
  const usableValues = numericColumns
    .map((col) => {
      const returnedValue = tableCellValue(row, col);
      return {
        label: prettifyName(col), value: artifactNumber(returnedValue, col, metadata),
        returnedValue, display: tableCellValue(displayRow, col),
      };
    })
    .filter(
      (item): item is typeof item & { value: number } => item.value !== null,
    );

  if (usableValues.length === 0) return null;

  if (usableValues.length === 1) {
    return {
      kind: "metric",
      ...(usableValues.length < numericColumns.length ? { omittedMeasures: true } : {}),
      dimension: usableValues[0]!.label,
      labels: [usableValues[0]!.label],
      series: [
        {
          name: usableValues[0]!.label,
          values: [usableValues[0]!.value],
          returnedValues: [usableValues[0]!.returnedValue],
          ...(displayRow && { displayValues: [usableValues[0]!.display] }),
        },
      ],
    };
  }

  const avgLabelLen =
    usableValues.reduce((sum, item) => sum + item.label.length, 0) /
    usableValues.length;
  return {
    kind: avgLabelLen > 10 || usableValues.length > 5 ? "hbar" : "bar",
    dimension: MEASURES_DIMENSION,
    labels: usableValues.map((item) => item.label),
    series: [
      {
        name: VALUE_SERIES_NAME,
        values: usableValues.map((item) => item.value),
        returnedValues: usableValues.map((item) => item.returnedValue),
        ...(displayRow && { displayValues: usableValues.map((item) => item.display) }),
      },
    ],
    ...(usableValues.length < numericColumns.length ? { omittedMeasures: true } : {}),
  };
}

function chooseChartKind(
  labels: string[],
  temporal: boolean,
  series: AutoChartSeries[],
): AutoChartKind {
  if (temporal) return "line";
  if (
    series.length === 1 &&
    labels.length > 1 &&
    labels.length <= 8 &&
    hasCompletePieWeights(series[0]!.values)
  ) {
    return "pie";
  }
  const avgLen =
    labels.reduce((sum, l) => sum + l.length, 0) / labels.length;
  if (labels.length <= 20 && avgLen > 12) return "hbar";
  return "bar";
}

export function prettifyName(value: string): string {
  return value
    .replace(/[_-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/\b\w/g, (char) => char.toUpperCase());
}
