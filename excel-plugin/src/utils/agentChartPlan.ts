/// <reference types="office-js" />
/**
 * Ask Tessallite -> Excel chart, built from the agent's own visual artifact.
 *
 * The agent service decides the chart (type, column roles, shaped rows with
 * the period already joined and helper columns dropped) and ships it in the
 * turn's `rendered_output` as the `tessallite.visual.v1` artifact the task
 * pane renders. Insert Chart maps that artifact to an Excel chart with the
 * SAME column rules the pane's ECharts builder applies
 * (shared-ui `VisualArtifactBlock`): nothing is detected, recommended or
 * inferred on this side. Presentation is the only client-side decision:
 * which Excel chart enum stands for the agent's chart type.
 *
 * The Report Builder and KPI tab build charts from model metadata through
 * `excelCharts.ts` and are not affected by this module.
 */
import type { VisualArtifact } from '@tessallite/shared-ui';
import {
  artifactColumnMembers, artifactLabel, artifactNumber, firstNumericArtifactColumn, groupArtifactSeries,
  hasCompletePieWeights, isLongStackedArtifact, numericArtifactColumns,
} from '@tessallite/shared-ui/utils/artifactValues';
import { tableCellValue } from '@tessallite/shared-ui/utils/spreadsheetLiteral';
import { assertChartSeriesLimit, getChartTypeEnum, type ChartTypeRecommendation } from './excelCharts';
import type { WorksheetColumnType, WorksheetValue } from './dataTypes';
import { writeWorksheetRows } from './officeSpike';

export interface AgentChartPlan {
  chartType: ChartTypeRecommendation;
  /** Agent chart type the plan was derived from (for titles/diagnostics). */
  agentChartType: string;
  headers: string[];
  rows: WorksheetValue[][];
  /** Chart data with display labels for the typed categories. */
  plotRows: WorksheetValue[][];
  columnTypes?: readonly (WorksheetColumnType | undefined)[];
  formatTokens?: readonly (string | undefined)[];
  numberFormats?: readonly (string | undefined)[];
  currency?: string;
  categoryAxisTitle: string;
  valueAxisTitle: string;
}

// Presentation mapping only. A trend broken by a category is a plain
// multi-series line (Excel's stacked line displaces values); stacked columns
// are reserved for the agent's stacked_bar.
const AGENT_TO_EXCEL: Record<string, ChartTypeRecommendation> = {
  line: 'line',
  multi_line: 'line',
  multi_line_wide: 'line',
  bar: 'columnClustered',
  grouped_bar: 'columnClustered',
  stacked_bar: 'columnStacked',
  h_bar: 'barClustered',
  pie: 'pie',
};

function worksheetCategory(value: unknown, caption: string): WorksheetValue {
  if (caption === artifactLabel(value) && (typeof value === 'number' || typeof value === 'boolean')) {
    return value;
  }
  return caption;
}

/**
 * The Excel chart plan for an agent turn, or null when the turn has no chart
 * (no artifact, table-only, KPI, or nothing to plot).
 */
export function buildAgentChartPlan(
  artifact: VisualArtifact | null | undefined,
  columnTypesByColumn?: ReadonlyMap<string, WorksheetColumnType | undefined>,
): AgentChartPlan | null {
  if (!artifact) return null;
  const agentType = artifact.chart_type;
  if (!agentType || agentType === 'kpi' || artifact.rows.length === 0) return null;
  const chartType = tableCellValue(AGENT_TO_EXCEL, agentType);
  const xCol = artifact.columns[0];
  if (!chartType || !xCol) return null;

  // Every plan starts with the original category column. Remaining columns
  // hold measures, including when series values become column headers.
  const categoryType = columnTypesByColumn?.get(xCol);
  const layout = {
    chartType, agentChartType: agentType, categoryAxisTitle: xCol,
    currency: artifact.currency_code,
    ...(categoryType ? { columnTypes: [categoryType] } : {}),
  };

  const measureFormats = (columns: readonly string[]) => {
    const formatsFor = (formats: Record<string, string | null> | undefined) => formats && [
      undefined, ...columns.map(column => tableCellValue(formats, column) ?? undefined),
    ];
    return {
      formatTokens: formatsFor(artifact.measure_formats),
      numberFormats: formatsFor(artifact.worksheet_formats),
    };
  };

  if (agentType === 'pie') {
    const valueCol = firstNumericArtifactColumn(artifact.rows, artifact.columns.slice(1), artifact);
    if (!valueCol) return null;
    const values = artifact.rows.map(row => artifactNumber(tableCellValue(row, valueCol), valueCol, artifact));
    if (!hasCompletePieWeights(values)) return null;
    const members = artifactColumnMembers(artifact.rows, xCol, artifact.chart_members);
    return {
      ...layout,
      headers: [xCol, valueCol],
      ...measureFormats([valueCol]),
      rows: members.map(({ label }, index) => [worksheetCategory(tableCellValue(artifact.rows[index], xCol), label), values[index]!]),
      plotRows: members.map(({ label }, index) => [label, values[index]!]),
      valueAxisTitle: valueCol,
    };
  }

  const longSeries = agentType === 'multi_line'
    || (agentType === 'stacked_bar' && isLongStackedArtifact(artifact.columns, artifact.binding));
  if (longSeries) {
    const seriesCol = artifact.columns[1];
    const valueCol = firstNumericArtifactColumn(artifact.rows, artifact.columns.slice(2), artifact);
    if (!seriesCol || !valueCol) return null;
    const grouped = groupArtifactSeries(artifact.rows, xCol, seriesCol, artifact.chart_members, {
      tableRows: artifact.table_rows,
      columnRoles: artifact.column_roles,
    });
    if (!grouped) return null;
    const { series, categories } = grouped;
    // A sparse answer can expand quadratically when converted to a worksheet.
    assertChartSeriesLimit(series.length);
    const data = categories.map(({ rowIndexes }) => series.map(({ key }) => {
      const index = rowIndexes.get(key);
      return index === undefined ? '' : artifactNumber(tableCellValue(artifact.rows[index], valueCol), valueCol, artifact) ?? '';
    }));
    return {
      ...layout,
      headers: [xCol, ...series.map(({ label }) => label)],
      ...measureFormats(series.map(() => valueCol)),
      rows: categories.map(({ value, label }, index) => [worksheetCategory(value, label), ...data[index]!]),
      plotRows: categories.map(({ label }, index) => [label, ...data[index]!]),
      valueAxisTitle: valueCol,
    };
  }

  const numericColumns = numericArtifactColumns(artifact.rows, artifact.columns.slice(1), artifact);
  if (numericColumns.length === 0) return null;
  assertChartSeriesLimit(numericColumns.length);
  const members = artifactColumnMembers(artifact.rows, xCol, artifact.chart_members);
  const data = artifact.rows.map(row =>
    numericColumns.map(col => artifactNumber(tableCellValue(row, col), col, artifact) ?? ''),
  );
  return {
    ...layout,
    headers: [xCol, ...numericColumns],
    ...measureFormats(numericColumns),
    rows: members.map(({ label }, index) => [worksheetCategory(tableCellValue(artifact.rows[index], xCol), label), ...data[index]!]),
    plotRows: members.map(({ label }, index) => [label, ...data[index]!]),
    valueAxisTitle: numericColumns.join(' / '),
  };
}

/**
 * Write the plan's data block below the result table and create the chart
 * from it. The data is already in chart form; no column separation runs.
 */
export async function createAgentChartOnSheet(
  context: Excel.RequestContext,
  sheet: Excel.Worksheet,
  plan: AgentChartPlan,
  resultRowCount: number,
  title?: string,
): Promise<Excel.Chart> {
  const { plotRows } = plan;
  const dataRowCount = plotRows.length + 1;
  const dataColCount = plan.headers.length;
  const startRow = resultRowCount + 3;
  const chartDataRange = sheet.getRangeByIndexes(startRow, 0, dataRowCount, dataColCount);
  await writeWorksheetRows(context, sheet, startRow, 0, plotRows, {
    headers: plan.headers, formatTokens: plan.formatTokens, numberFormats: plan.numberFormats, currency: plan.currency,
  });

  const chart = sheet.charts.add(getChartTypeEnum(plan.chartType), chartDataRange, Excel.ChartSeriesBy.columns);
  const chartTop = startRow + dataRowCount + 1;
  chart.setPosition(`A${chartTop + 1}`, `K${chartTop + 21}`);
  chart.title.text = title || plan.valueAxisTitle || 'Tessallite Result';
  return chart;
}

/** Non-critical axis titles, for a chart that has axes. */
export function applyAgentChartAxisTitles(chart: Excel.Chart, plan: AgentChartPlan): void {
  const categoryAxis = chart.axes.getItem(Excel.ChartAxisType.category);
  categoryAxis.title.text = plan.categoryAxisTitle;
  categoryAxis.title.visible = true;
  const valueAxis = chart.axes.getItem(Excel.ChartAxisType.value);
  valueAxis.title.text = plan.valueAxisTitle;
  valueAxis.title.visible = true;
}
