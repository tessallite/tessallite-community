/// <reference types="office-js" />

import type { ResultMeta } from '@tessallite/shared-ui';
import { artifactNumber, type ArtifactNumericMetadata } from '@tessallite/shared-ui/utils/artifactValues';
import { tableCellValue } from '@tessallite/shared-ui/utils/spreadsheetLiteral';
import { writeWorksheetRows } from './officeSpike';
import { unsafeWholeNumber } from './measureValues';
import { toWorksheetValue, type WorksheetValue } from './dataTypes';
import { hasOwnField, resultDrillColumns, type DrillResultColumn } from './drillMetadata';
import { distinctPivotMemberCaptions, pivotMemberKey, pivotMemberLabel } from './pivotMembers';
import chartLimits from './excelChartLimits.json';

export class ChartSeriesLimitError extends Error {
  constructor(readonly seriesCount: number, readonly maxSeries: number) {
    super(`Chart needs ${seriesCount} series, exceeding Excel's limit of ${maxSeries}`);
    this.name = 'ChartSeriesLimitError';
  }
}

export function assertChartSeriesLimit(seriesCount: number): void {
  if (seriesCount > chartLimits.maxSeries) {
    throw new ChartSeriesLimitError(seriesCount, chartLimits.maxSeries);
  }
}

export type ChartTypeRecommendation = 'line' | 'columnClustered' | 'columnStacked' | 'barClustered' | 'pie' | 'doughnut';

export interface ChartRecommendation {
  chartType: ChartTypeRecommendation;
  confidence: 'high' | 'medium' | 'low';
  reason: string;
}

export function getChartTypeEnum(type: ChartTypeRecommendation): Excel.ChartType {
  switch (type) {
    case 'line': return Excel.ChartType.line;
    case 'columnClustered': return Excel.ChartType.columnClustered;
    case 'columnStacked': return Excel.ChartType.columnStacked;
    case 'barClustered': return Excel.ChartType.barClustered;
    case 'pie': return Excel.ChartType.pie;
    case 'doughnut': return Excel.ChartType.doughnut;
    default: return Excel.ChartType.columnClustered;
  }
}

export interface ChartFieldAnnotation {
  title: string;
  type: string;
  /**
   * Bug-10302: the field's entity UUID when the producer knows it. Agent turns
   * carry it on every citation, and drill-through routes take a measure UUID as
   * a path parameter, so preserving it here lets an Agent-inserted table be
   * drilled without a second measures fetch. Absent for annotations that carry
   * no identity (the query-router's own result annotation).
   */
  id?: string;
  /** The measure's format token and its ready worksheet code. */
  format?: string | null;
  worksheet_format?: string;
  /**
   * The allocated chart headers carrying this field after reshaping. When
   * present, they replace the technical key and title as header aliases.
   */
  headers?: string[];
}

export interface ChartAnnotation {
  shape?: 'crossTab';
  measures?: Record<string, ChartFieldAnnotation>;
  dimensions?: Record<string, ChartFieldAnnotation>;
  timeDimensions?: Record<string, ChartFieldAnnotation>;
}

function annotationKeys(
  fields: Record<string, ChartFieldAnnotation> | undefined,
): Set<string> {
  const keys = new Set<string>();
  for (const [key, field] of Object.entries(fields || {})) {
    for (const header of field.headers ?? [key, field.title]) keys.add(header);
  }
  return keys;
}

export function hasChartColumnRoles(headers: string[], annotation?: ChartAnnotation): boolean {
  const measures = annotationKeys(annotation?.measures);
  const dimensions = new Set([
    ...annotationKeys(annotation?.dimensions),
    ...annotationKeys(annotation?.timeDimensions),
  ]);
  // A measure-only result gets a synthetic category in the chart.
  return new Set(headers).size === headers.length
    && headers.some(header => measures.has(header))
    && headers.every(header => measures.has(header) !== dimensions.has(header));
}

/** Only a returned number plots; text, including numeric-looking text, stays text. */
function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

/**
 * Build the row matrix used by the chart, table and local-pivot insertion paths.
 *
 * Agent-service queries use the general `/execute` route, whose exact decimals
 * cross the JSON boundary as strings that the result metadata names in
 * `decimal_columns` (or types as numeric in `column_types`). Only such a
 * string of a measure or calculated column becomes a number; any other returned
 * text, such as a text measure "0042" or a numeric member, stays text.
 */
export function buildChartRowsFromRecords(
  headers: string[],
  records: Array<Record<string, unknown>>,
  annotation?: ChartAnnotation,
  columns = resultDrillColumns(headers, annotation),
  numericMetadata?: ArtifactNumericMetadata | null,
): WorksheetValue[][] {
  return records.map(record => columns.map(({ key, role }) => {
    const value = tableCellValue(record, key);
    if (role === 'measure') {
      const parsed = artifactNumber(value, key, numericMetadata);
      if (parsed !== null) return parsed;
    } else if (!role && !hasOwnField(numericMetadata?.column_types, key)) {
      // A calculated column has neither a role nor a declared member type.
      // A whole number that Excel cannot hold exactly may be an identifier.
      const parsed = artifactNumber(value, key, numericMetadata);
      if (parsed !== null && !unsafeWholeNumber(parsed)) return parsed;
    }
    if (isFiniteNumber(value) || typeof value === 'string' || typeof value === 'boolean') return value;
    return value == null ? '' : String(value);
  }));
}

/**
 * The annotation of Report Builder output columns, built from the
 * role the cross-tab gives each column. Its categories are the row dimensions
 * alone; each generated column is a series of the measure it was allocated
 * for, so every column member keeps its returned values, even when the result
 * carried no annotation. Column-member captions name series and never become
 * fields.
 */
export function reportChartAnnotation(
  annotation: ChartAnnotation | undefined,
  headers: readonly string[],
  columns: readonly DrillResultColumn[],
  pivoted = true,
): ChartAnnotation {
  const field = (fields: Record<string, ChartFieldAnnotation> | undefined, key: string) =>
    (hasOwnField(fields, key) ? fields![key] : undefined);
  type MappedField = ChartFieldAnnotation & { headers: string[] };
  const measures: Record<string, MappedField> = Object.create(null);
  const dimensions: Record<string, MappedField> = Object.create(null);
  const timeDimensions: Record<string, MappedField> = Object.create(null);
  columns.forEach(({ key, role }, i) => {
    const header = headers[i];
    if (role === 'measure') {
      const measure = field(annotation?.measures, key) ?? { title: key, type: 'measure' };
      const mapped = measures[key] ??= { ...measure, headers: [] };
      mapped.headers.push(header);
    } else if (role === 'dimension') {
      const time = field(annotation?.timeDimensions, key);
      const dimension = time ?? field(annotation?.dimensions, key) ?? { title: header, type: 'dimension' };
      const target = time ? timeDimensions : dimensions;
      const mapped = target[key] ??= { ...dimension, headers: [] };
      mapped.headers.push(header);
    }
  });
  return { shape: pivoted ? 'crossTab' : undefined, measures, dimensions, timeDimensions };
}

export function recommendChartType(
  headers: string[],
  rows: WorksheetValue[][],
  annotation?: ChartAnnotation,
): ChartRecommendation {
  const colCount = headers.length;
  const rowCount = rows.length;

  if (rowCount === 0 || colCount < 2) {
    return { chartType: 'columnClustered', confidence: 'low', reason: 'Insufficient data for chart recommendation' };
  }

  const times = annotationKeys(annotation?.timeDimensions);
  const measures = annotationKeys(annotation?.measures);
  const timeCount = headers.filter(header => times.has(header)).length;
  const measureCount = headers.filter(header => measures.has(header)).length;
  if (measureCount === colCount) {
    return { chartType: 'columnClustered', confidence: 'low', reason: 'No category axis was returned' };
  }
  const otherCount = headers.length - timeCount - measureCount;
  // A line must not connect unrelated categories. Only the long-form
  // single-measure pivot turns an additional category into separate lines.
  const splitSeries = annotation?.shape !== 'crossTab' && otherCount === 1 && measureCount === 1;
  if (timeCount && measureCount && (otherCount === 0 || splitSeries) && hasChartColumnRoles(headers, annotation)) {
    return { chartType: 'line', confidence: 'high', reason: 'Time axis with separate measure series' };
  }
  // Column roles alone never establish part-of-whole intent or additivity.
  return rowCount > 12
    ? { chartType: 'barClustered', confidence: 'high', reason: 'Many categories' }
    : { chartType: 'columnClustered', confidence: 'high', reason: 'Compare categories on a common value axis' };
}

/**
 * Bug-10062: pivot a long-format (time, category, measure) result into wide
 * form -- one row per time value, one column per distinct category value --
 * so a native Excel chart gets a real category axis (time) with one series
 * per category, instead of flattening both dimensions into a single combined
 * label. This mirrors the agent-service's own `multi_line` shape contract
 * (`services/agent-service/src/charts/selector.py` rule 2: date_dims==1 AND
 * cat_dims==1 AND measures==1), which the in-panel chart already renders
 * correctly -- only the Excel insert path lost the series/category split.
 *
 * A time axis can be split across more than one column (e.g. a separate
 * calendar year and calendar month column instead of one date column).
 * `timeIndices` accepts all of them and joins their values into one time-key
 * label per row; a nested map (time -> category -> value) keys the lookup so
 * no join/delimiter choice can collide with a data value.
 */
function pivotTimeCategoryMeasure(
  rows: unknown[][],
  timeIndices: number[],
  categoryIndex: number,
  measureIndex: number,
  timeTitle: string,
  backingRows: readonly WorksheetValue[][] | undefined,
): { chartHeaders: string[]; chartRows: WorksheetValue[][] } {
  const timeLabels = new Map<string, string>();
  const categoryLabels = new Map<string, string>();
  const valueByTime = new Map<string, Map<string, WorksheetValue>>();

  for (const [rowIndex, row] of rows.entries()) {
    const members = backingRows?.[rowIndex];
    const caption = (i: number) => (members ? String(members[i]) : pivotMemberLabel(row[i]));
    const timeLabel = timeIndices.map(caption).join('-');
    // Typed member identity keys every coordinate; captions are display only.
    const t = pivotMemberKey(timeIndices.map(i => row[i]));
    const c = pivotMemberKey([row[categoryIndex]]);
    timeLabels.set(t, timeLabel);
    categoryLabels.set(c, caption(categoryIndex));
    let byCategory = valueByTime.get(t);
    if (!byCategory) { byCategory = new Map(); valueByTime.set(t, byCategory); }
    if (byCategory.has(c)) throw new Error('Duplicate chart coordinate');
    byCategory.set(c, toWorksheetValue(row[measureIndex]));
  }

  // Each series member expands to a cell for every axis member.
  assertChartSeriesLimit(categoryLabels.size);
  const categoryOrder = [...categoryLabels.keys()];
  const axisCaptions = distinctPivotMemberCaptions(timeLabels);
  const seriesCaptions = distinctPivotMemberCaptions(categoryLabels);
  const chartHeaders = [timeTitle || 'Category', ...categoryOrder.map(c => String(seriesCaptions.get(c)))];
  const chartRows = [...timeLabels.keys()].map(t => {
    const byCategory = valueByTime.get(t);
    return [axisCaptions.get(t)!, ...categoryOrder.map(c => byCategory?.get(c) ?? '')];
  });

  return { chartHeaders, chartRows };
}

interface ChartSource {
  chartHeaders: string[];
  chartRows: WorksheetValue[][];
  categoryAxisTitle?: string;
}

export function separateColumns(
  headers: string[],
  rows: unknown[][],
  annotation?: ChartAnnotation,
  backingRows?: readonly WorksheetValue[][],
): ChartSource {
  const measureKeys = annotationKeys(annotation?.measures);
  const timeKeys = annotationKeys(annotation?.timeDimensions);
  const categoryKeys = annotationKeys(annotation?.dimensions);
  const dimKeys = new Set([...categoryKeys, ...timeKeys]);

  const dimIndices: number[] = [];
  const measureIndices: number[] = [];
  const timeIndices: number[] = [];
  const categoryIndices: number[] = [];

  for (let i = 0; i < headers.length; i++) {
    const h = headers[i];
    if (measureKeys.has(h)) {
      measureIndices.push(i);
    } else if (dimKeys.has(h)) {
      dimIndices.push(i);
      (timeKeys.has(h) ? timeIndices : categoryIndices).push(i);
    } else if (annotation) {
      // An annotation may omit a returned dimension. Unknown columns remain
      // categories; never infer a measure from their values in this case.
      dimIndices.push(i);
      categoryIndices.push(i);
    } else {
      const sample = rows.slice(0, 20);
      // When annotation is unavailable, only returned numbers are measures.
      const numCount = sample.filter(r => isFiniteNumber(r[i])).length;
      if (numCount > sample.length / 2) {
        measureIndices.push(i);
      } else {
        dimIndices.push(i);
        categoryIndices.push(i);
      }
    }
  }

  // Bug-10062: a measure broken down by two dimensions is a 2-D chart: one
  // dimension is the X axis, the other becomes the series. Pivot to wide form
  // instead of flattening both into one combined label per row. Product rule
  // (2026-09-16): this does not depend on recognising a date -- a detected
  // time axis (one column, or parts such as year + month) takes X; otherwise
  // the dimension with more distinct members takes X so the legend stays
  // short.
  if (annotation?.shape !== 'crossTab' && measureIndices.length === 1) {
    let xIndices: number[] | null = null;
    let seriesIndex: number | null = null;
    if (timeIndices.length >= 1 && categoryIndices.length === 1) {
      xIndices = timeIndices;
      seriesIndex = categoryIndices[0];
    } else if (timeIndices.length === 0 && categoryIndices.length === 2) {
      const [a, b] = categoryIndices;
      const cardinality = (i: number) => new Set(rows.map(r => pivotMemberKey([r[i]]))).size;
      const aFirst = cardinality(a) >= cardinality(b);
      xIndices = [aFirst ? a : b];
      seriesIndex = aFirst ? b : a;
    }
    if (xIndices && seriesIndex !== null) {
      const xTitle = xIndices
        .map(i => annotation?.timeDimensions?.[headers[i]]?.title
          ?? annotation?.dimensions?.[headers[i]]?.title
          ?? headers[i])
        .join(' / ');
      const pivoted = pivotTimeCategoryMeasure(
        rows, xIndices, seriesIndex, measureIndices[0], xTitle, backingRows,
      );
      return { ...pivoted, categoryAxisTitle: xTitle };
    }
  }

  const syntheticCategory = Boolean(annotation) && dimIndices.length === 0 && measureIndices.length > 0;
  if (dimIndices.length === 0 && !syntheticCategory) {
    // Every column can look numeric in an unannotated answer. Promote the
    // conventional first column to the category axis and remove it from the
    // measures so no index is emitted in both sets.
    const fallbackDimension = measureIndices.shift() ?? 0;
    dimIndices.push(fallbackDimension);
  }
  if (measureIndices.length === 0) {
    for (let i = 0; i < headers.length; i++) {
      if (!dimIndices.includes(i)) measureIndices.push(i);
    }
  }

  const chartHeaders = ['Category', ...measureIndices.map(i => headers[i])];
  // Each category is keyed by its typed tuple, so tuples whose joined
  // captions coincide still get distinct axis labels.
  const categories = rows.map((row, rowIndex) => {
    const members = backingRows?.[rowIndex];
    const caption = syntheticCategory ? 'Result' : dimIndices.map(i =>
      members ? String(members[i]) : pivotMemberLabel(row[i]),
    ).join(' / ');
    return [pivotMemberKey(dimIndices.map(i => row[i])), caption] as const;
  });
  const categoryCaptions = distinctPivotMemberCaptions(new Map(categories));
  const chartRows = rows.map((row, rowIndex) => {
    const label = categoryCaptions.get(categories[rowIndex][0])!;
    const values = measureIndices.map(i => toWorksheetValue(row[i]));
    return [label, ...values];
  });

  return { chartHeaders, chartRows };
}

export function prepareChartSource(
  headers: string[],
  rows: unknown[][],
  annotation?: ChartAnnotation,
  backingRows?: readonly WorksheetValue[][],
): ChartSource {
  const source = separateColumns(headers, rows, annotation, backingRows);
  assertChartSeriesLimit(source.chartHeaders.length - 1);
  return source;
}

/**
 * Bug-6733: chart creation is split into a critical core (data range, chart
 * object, position, title) and non-critical axis formatting. The core is
 * synced first so the chart exists regardless of whether axis-title writes
 * fail on certain Excel hosts / chart types. The caller
 * (`useExcel.insertChart`) syncs the core, then applies axis formatting in
 * a separate non-fatal sync -- so a post-insert axis error never propagates
 * as "Insert failed" when the chart was actually created.
 */
export async function createChartOnSheet(
  context: Excel.RequestContext,
  chartType: Excel.ChartType,
  sheet: Excel.Worksheet,
  { chartHeaders, chartRows }: ChartSource,
  backingRowCount: number,
  title?: string,
): Promise<Excel.Chart> {
  const dataRowCount = chartRows.length + 1;
  const dataColCount = chartHeaders.length;
  const startRow = backingRowCount + 3;
  const chartDataRange = sheet.getRangeByIndexes(startRow, 0, dataRowCount, dataColCount);
  await writeWorksheetRows(context, sheet, startRow, 0, chartRows, { headers: chartHeaders });

  const chart = sheet.charts.add(chartType, chartDataRange, Excel.ChartSeriesBy.columns);
  const chartTop = startRow + dataRowCount + 1;
  chart.setPosition(`A${chartTop + 1}`, `K${chartTop + 21}`);
  chart.title.text = title || 'Tessallite Result';

  return chart;
}

/** Pie and doughnut charts have no axes, so axis titles do not apply to them. */
export function chartHasAxes(chartType: ChartTypeRecommendation): boolean {
  return chartType !== 'pie' && chartType !== 'doughnut';
}

/**
 * Bug-6733: non-critical axis formatting extracted from the chart creation
 * path. If this throws on `context.sync()` (e.g. pie charts that do not
 * support category axes in some Excel hosts), the chart itself is already
 * persisted. Called by `useExcel.insertChart` inside a try-catch after the
 * core chart sync succeeds.
 *
 * R1 Finding 2: `fallbackMeasureHeaders` restores the pre-refactor
 * behaviour where the value-axis title fell back to `chartHeaders.slice(1)`
 * (the actual column names from the data range) when `annotation.measures`
 * is absent. Without it, the Ask-Tessallite and KPI-panel chart paths
 * (which pass no annotation) would show a generic "Value" axis title
 * instead of the real measure name.
 */
export function applyChartAxisFormatting(
  chart: Excel.Chart,
  annotation?: {
    measures?: Record<string, { title: string; type: string }>;
    dimensions?: Record<string, { title: string; type: string }>;
    timeDimensions?: Record<string, { title: string; type: string }>;
  },
  fallbackMeasureHeaders?: string[],
  categoryAxisTitleOverride?: string,
): void {
  const dimNames: string[] = [];
  if (annotation?.dimensions) {
    for (const d of Object.values(annotation.dimensions)) dimNames.push(d.title);
  }
  if (annotation?.timeDimensions) {
    for (const d of Object.values(annotation.timeDimensions)) dimNames.push(d.title);
  }
  const measureNames = annotation?.measures
    ? Object.values(annotation.measures).map(m => m.title)
    : (fallbackMeasureHeaders ?? []);

  const categoryAxis = chart.axes.getItem(Excel.ChartAxisType.category);
  // Bug-10062: after a time-vs-category pivot, the category axis is the time
  // dimension alone -- the other dimension became the series/legend, not a
  // second axis label. `categoryAxisTitleOverride` carries that through;
  // falling back to joining every dimension title stays correct for the
  // unpivoted (single-dimension or flattened) case.
  categoryAxis.title.text = categoryAxisTitleOverride || dimNames.join(' / ') || 'Category';
  categoryAxis.title.visible = true;

  const valueAxis = chart.axes.getItem(Excel.ChartAxisType.value);
  valueAxis.title.text = measureNames.join(' / ') || 'Value';
  valueAxis.title.visible = true;
}

/** Citations supply field identities and legacy roles when the result lacks a role map. */
export function buildAnnotationFromCitations(
  citations: Array<{ kind: string; name: string; display_name: string; id?: string }> | null | undefined,
): ChartAnnotation | undefined {
  if (!citations || citations.length === 0) return undefined;
  const measures: Record<string, ChartFieldAnnotation> = Object.create(null);
  const dimensions: Record<string, ChartFieldAnnotation> = Object.create(null);
  for (const c of citations) {
    // Bug-10302: the citation's id IS the measure/dimension UUID. Carrying it
    // through is what lets an Agent-inserted table be drilled: the drill route
    // takes the measure UUID, and nothing else in the turn supplies it.
    if (c.kind === 'measure') {
      measures[c.name] = { title: c.display_name, type: 'measure', id: c.id };
    } else if (c.kind === 'dimension') {
      dimensions[c.name] = { title: c.display_name, type: 'dimension', id: c.id };
    }
  }
  if (Object.keys(measures).length === 0 && Object.keys(dimensions).length === 0) return undefined;
  return { measures, dimensions };
}

/** The model currency of the answer's money columns, when it has any. */
export function answerCurrency(meta: ResultMeta | null | undefined): string | undefined {
  return Object.values(meta?.currency_columns ?? {})[0];
}

/** The annotation with the formats the answer itself declares for its measure columns. */
export function withAnswerFormats(
  annotation: ChartAnnotation | undefined, meta: ResultMeta | null | undefined,
): ChartAnnotation | undefined {
  const declared = meta?.annotation?.measures;
  if (!declared) return annotation;
  const measures: Record<string, ChartFieldAnnotation> = Object.create(null);
  for (const [name, field] of Object.entries(annotation?.measures ?? {})) measures[name] = field;
  for (const [name, { format, worksheet_format }] of Object.entries(declared)) {
    measures[name] = { ...(measures[name] ?? { title: name, type: 'measure' }), format, worksheet_format };
  }
  return { ...annotation, measures };
}
