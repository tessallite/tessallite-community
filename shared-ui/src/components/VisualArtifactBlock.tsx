import { useEffect, useMemo, useRef } from "react";
import { Box, Stack, Typography } from "@mui/material";
import * as echarts from "echarts/core";
import { BarChart, LineChart, PieChart } from "echarts/charts";
import {
  AriaComponent,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  TitleComponent,
  ToolboxComponent,
  TooltipComponent,
} from "echarts/components";
import { LegacyGridContainLabel } from "echarts/features";
import { SVGRenderer } from "echarts/renderers";
import type { EChartsCoreOption } from "echarts/core";
import { ErrorBoundary } from "./ErrorBoundary";
import { DataTableBlock } from "./DataTableBlock";
import { isPartialResult } from "./ResultCompletenessNotice";
import { chartColors, resolveEchartsThemeName } from "../utils/echartsTheme";
import { useCompactChartHeight } from "../utils/chartLayout";
import { useChatContext } from "../providers/ChatProvider";
import { stackedExtents, valueAxisRange } from "../utils/axisBounds";
import { prettifyName } from "../utils/chartSpec";
import { chartCoverageLayout, watchChartCoverage } from "../utils/chartExportCoverage";
import {
  artifactColumnMembers, artifactDisplayValue, artifactNumber, firstNumericArtifactColumn, groupArtifactSeries,
  hasCompletePieWeights, isLongStackedArtifact, numericArtifactColumns, type ArtifactChartMembers, type ArtifactNumericMetadata,
} from "../utils/artifactValues";
import { cartesianSeriesData, pieSeriesData } from "../utils/chartTooltip";
import { tableCellValue } from "../utils/spreadsheetLiteral";
import type { ResultColumnRoles, ResultMeta, ResultTable } from "../types/turn";

echarts.use([
  BarChart,
  LineChart,
  PieChart,
  AriaComponent,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  TitleComponent,
  ToolboxComponent,
  TooltipComponent,
  LegacyGridContainLabel,
  SVGRenderer,
]);

// Chart-option builders run outside React and receive the shared translation function.
type TFn = (key: string, params?: Record<string, string | number>) => string;

const SUPPORTED_CHARTS = new Set([
  "bar",
  "h_bar",
  "line",
  "pie",
  "multi_line",
  "multi_line_wide",
  "grouped_bar",
  "stacked_bar",
]);

export interface VisualArtifact extends ResultTable, ArtifactNumericMetadata {
  kind: "tessallite.visual.v1";
  renderer: "echarts";
  chart_type: string | null;
  columns: string[];
  rows: Record<string, unknown>[];
  /** Typed member keys and captions by dimension, in chart row order. */
  chart_members?: ArtifactChartMembers;
  /** Governed output roles when carried on the artifact or merged from result_meta. */
  column_roles?: ResultColumnRoles;
  /** Governed format tokens keyed by the returned measure aliases. */
  measure_formats?: Record<string, string | null>;
  worksheet_formats?: Record<string, string>;
  currency_code?: string;
  palette?: string;
  size?: "sm" | "md" | "lg";
  include_table?: boolean;
  legacy_html?: string;
  // Column bindings from the agent. For a value banner, `labels` is the
  // comma-joined list of dimension columns to print above the value cards.
  binding?: Record<string, string>;
}

export function parseVisualArtifact(
  value: string | null | undefined,
  metadata?: (ArtifactNumericMetadata & { column_roles?: ResultColumnRoles }) | null,
): VisualArtifact | null {
  if (!value || !value.trim().startsWith("{")) return null;
  try {
    const parsed = JSON.parse(value) as Partial<VisualArtifact>;
    if (
      parsed.kind === "tessallite.visual.v1" &&
      parsed.renderer === "echarts" &&
      Array.isArray(parsed.columns) &&
      Array.isArray(parsed.rows)
    ) {
      const artifact = parsed as VisualArtifact;
      return {
        ...artifact,
        column_types: artifact.column_types ?? metadata?.column_types,
        column_roles: artifact.column_roles ?? metadata?.column_roles,
        decimal_columns: artifact.decimal_columns && metadata?.decimal_columns
          ? [...new Set([...artifact.decimal_columns, ...metadata.decimal_columns])]
          : artifact.decimal_columns ?? metadata?.decimal_columns,
      };
    }
  } catch {
    return null;
  }
  return null;
}

export function hasAmbiguousLongSeriesProjection(
  artifact: VisualArtifact,
  columnRoles?: ResultColumnRoles,
): boolean {
  const chartType = artifact.chart_type;
  if (!chartType || artifact.rows.length === 0) return false;
  const isLong = chartType === "multi_line"
    || (chartType === "stacked_bar" && isLongStackedArtifact(artifact.columns, artifact.binding));
  if (!isLong) return false;
  const [xCol, seriesCol] = artifact.columns;
  const valueCol = firstNumericArtifactColumn(artifact.rows, artifact.columns.slice(2), artifact);
  if (!xCol || !seriesCol || !valueCol) return false;
  return groupArtifactSeries(artifact.rows, xCol, seriesCol, artifact.chart_members, {
    tableRows: artifact.table_rows,
    columnRoles: columnRoles ?? artifact.column_roles,
  }) === null;
}

export function getCanonicalTableRows(table: ResultTable | null | undefined) {
  return table?.table_rows?.length ? table.table_rows : undefined;
}

export function VisualArtifactBlock({
  artifact,
  resultMeta,
  echartsTheme,
  heightOverride,
  compact = false,
  showExport = true,
  exportNotice,
  tableFallback,
  hasSiblingTable = false,
}: {
  artifact: VisualArtifact;
  resultMeta?: ResultMeta | null;
  echartsTheme?: Record<string, unknown>;
  /**
   * Replaces the computed canvas height. Used by the maximised view, which
   * needs the chart to fill the dialog rather than sit at its inline size.
   * The existing ResizeObserver re-lays the chart out when this changes.
  */
  heightOverride?: number | string;
  compact?: boolean;
  /** Hide the chart's image export when the host owns export. */
  showExport?: boolean;
  exportNotice?: string;
  /** Host provides its own export controls. */
  tableFallback?: React.ReactNode;
  /** Host already renders the governed result table right below this block. */
  hasSiblingTable?: boolean;
}) {
  if (artifact.chart_type === "kpi") {
    return <KpiCards artifact={artifact} />;
  }
  const tableRows = artifact.table_rows ?? artifact.rows;
  const fallback = tableFallback ?? (
    <DataTableBlock
      rows={tableRows}
      displayRows={artifact.table_display_rows}
      memberLabels={artifact.table_member_labels}
      numericMetadata={artifact}
      compact={compact}
      answerPartial={isPartialResult(resultMeta, tableRows.length)}
      exportNotice={exportNotice}
    />
  );
  const columnRoles = resultMeta?.column_roles ?? artifact.column_roles;
  const ambiguousProjection = hasAmbiguousLongSeriesProjection(artifact, columnRoles);
  return (
    <ErrorBoundary fallback={fallback}>
      <ArtifactChart
        artifact={artifact}
        columnRoles={columnRoles}
        echartsTheme={echartsTheme}
        heightOverride={heightOverride}
        compact={compact}
        showExport={showExport}
        answerPartial={isPartialResult(resultMeta, artifact.rows.length)}
        exportNotice={exportNotice}
        unavailable={tableFallback ?? (artifact.include_table === false ? fallback : null)}
        ambiguousFallback={ambiguousProjection ? (tableFallback ?? (hasSiblingTable ? null : fallback)) : undefined}
        ambiguousProjection={ambiguousProjection}
      />
    </ErrorBoundary>
  );
}

function ArtifactChart({
  artifact, columnRoles, echartsTheme, heightOverride, compact, showExport, answerPartial, exportNotice, unavailable,
  ambiguousFallback, ambiguousProjection,
}: {
  artifact: VisualArtifact;
  columnRoles?: ResultColumnRoles;
  echartsTheme?: Record<string, unknown>;
  heightOverride?: number | string;
  compact: boolean;
  showExport: boolean;
  answerPartial: boolean;
  exportNotice?: string;
  unavailable: React.ReactNode;
  ambiguousFallback?: React.ReactNode;
  ambiguousProjection: boolean;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  const { t } = useChatContext();
  const partialLabel = t("resultCompleteness.partialLabel");
  const coverageLines = useMemo(() => {
    const lines = [];
    if (answerPartial) lines.push(partialLabel);
    if (exportNotice) lines.push(exportNotice);
    return lines;
  }, [answerPartial, exportNotice, partialLabel]);

  // Bug-6555 — resolve the theme to a stable per-object global name (shared
  // WeakMap resolver) so distinct themes never collide and identical themes
  // never leak the ECharts registry. Same resolver as ChartBlock; see
  // utils/echartsTheme.ts. (Previously this registered under the shared global
  // name "tessallite", which collided across instances with different themes.)
  const themeName = resolveEchartsThemeName(echartsTheme);

  // Bug-9921 — the compact chart height is derived from the pane's visible
  // height (see utils/chartLayout.ts), not a literal, so it adapts as the
  // Excel task pane is resized. No-op when not compact.
  const compactHeight = useCompactChartHeight(compact);

  const option = useMemo(() => {
    const coverage = showExport ? chartCoverageLayout(coverageLines, !answerPartial) : undefined;
    const chartOption = buildEchartsOption(artifact, t, compact, coverage?.height ?? 0, columnRoles);
    if (!chartOption) return null;
    const colored = { ...chartOption, color: chartColors(artifact.palette) };
    if (!coverage) return colored;
    return {
      ...colored,
      title: coverage.title,
      toolbox: { right: 8, top: 0, feature: { saveAsImage: { title: t("chart.exportTitle") } } },
    };
  }, [artifact, t, compact, showExport, answerPartial, coverageLines, columnRoles]);

  useEffect(() => {
    if (!containerRef.current || !option) return;
    const chart = chartRef.current ?? echarts.init(
      containerRef.current,
      themeName,
      { renderer: "svg" },
    );
    chartRef.current = chart;
    try {
      chart.setOption(option, true);
    } catch (error) {
      chart.dispose();
      chartRef.current = null;
      throw error;
    }
    const stopWatchingCoverage = showExport && !answerPartial
      ? watchChartCoverage(chart, coverageLines, partialLabel)
      : undefined;
    if (typeof ResizeObserver === "undefined") {
      const resize = () => chart.resize();
      window.addEventListener("resize", resize);
      return () => {
        window.removeEventListener("resize", resize);
        stopWatchingCoverage?.();
      };
    }
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(containerRef.current);
    return () => {
      observer.disconnect();
      stopWatchingCoverage?.();
    };
  }, [option, themeName, showExport, answerPartial, coverageLines, partialLabel]);

  // ECharts applies a theme only when an instance is created, so a new theme
  // (the workspace switching light/dark) replaces the instance; the effect
  // above then re-creates it with the current option.
  useEffect(() => {
    return () => {
      chartRef.current?.dispose();
      chartRef.current = null;
    };
  }, [themeName]);

  if (!option) {
    if (ambiguousProjection) {
      return (
        <>
          <Typography variant="body2" color="text.secondary" sx={{ my: 1 }}>
            {t("chart.ambiguousProjection")}
          </Typography>
          {ambiguousFallback}
        </>
      );
    }
    return unavailable;
  }

  return (
    <Box
      sx={{
        mt: compact ? 0 : 1,
        border: compact ? 0 : 1,
        borderColor: "divider",
        borderRadius: compact ? 0 : 1,
        bgcolor: "background.paper",
        minWidth: 0,
      }}
    >
      {!compact && (
        <Box
          sx={{
            px: 1.5,
            pt: 1.25,
            pb: 0.25,
            display: "flex",
            justifyContent: "space-between",
            alignItems: "baseline",
            gap: 1,
          }}
        >
          <Typography variant="caption" color="text.secondary" fontWeight={600}>
            {chartTitle(artifact, t)}
          </Typography>
        </Box>
      )}
      <Box
        ref={containerRef}
        role="img"
        aria-label={t("chart.ariaLabel", { title: chartTitle(artifact, t) })}
        sx={{
          height: heightOverride ?? (compact ? compactHeight : chartHeight(artifact)),
          width: "100%",
          minWidth: 0,
        }}
      />
    </Box>
  );
}

function KpiCards({ artifact }: { artifact: VisualArtifact }) {
  const columns = artifact.columns;
  const row = artifact.rows[0];
  const display = chartDisplayRows(artifact)?.[0];
  const labels = (artifact.binding?.labels ?? "")
    .split(",")
    .filter((col) => col && columns.includes(col));
  // Bug-10148 / FC-06: honour declared card/value bindings. Do not drop
  // date/text analytical outputs merely because another column is numeric.
  const declared = (artifact.binding?.cards ?? artifact.binding?.value ?? "")
    .split(",")
    .map((col) => col.trim())
    .filter((col) => col && columns.includes(col) && !labels.includes(col));
  const valueCols = columns.filter((col) => !labels.includes(col));
  const cards = declared.length > 0 ? declared : valueCols;
  const displayValue = (col: string, value: unknown) => artifactDisplayValue(value, tableCellValue(display, col));
  return (
    <Stack direction="row" flexWrap="wrap" gap={1} sx={{ mt: 1 }}>
      {labels.length > 0 && (
        <Typography variant="subtitle1" fontWeight={700} sx={{ flexBasis: "100%" }}>
          {labels.map((col) => `${prettifyName(col)}: ${displayValue(col, tableCellValue(row, col))}`).join(" · ")}
        </Typography>
      )}
      {cards.map((col) => {
        const value = tableCellValue(row, col);
        return (
          <Box
            key={col}
            sx={{
              flex: "1 1 180px",
              minWidth: 160,
              border: 1,
              borderColor: "divider",
              borderRadius: 1,
              p: 1.5,
              bgcolor: "background.paper",
              backgroundImage: `linear-gradient(135deg, ${chartColors(artifact.palette)[0]}1a, transparent 58%)`,
            }}
          >
            <Typography variant="caption" color="text.secondary" fontWeight={700}>
              {prettifyName(col)}
            </Typography>
            <Typography sx={{ mt: 0.5, fontSize: 30, lineHeight: 1.05, fontWeight: 750, color: value == null ? "text.disabled" : undefined }}>
              <bdi>{displayValue(col, value)}</bdi>
            </Typography>
          </Box>
        );
      })}
    </Stack>
  );
}

function chartDisplayRows(artifact: VisualArtifact) {
  // The Agent projects chart columns in the same source-row order as the table.
  const rows = artifact.table_display_rows;
  return rows?.length === artifact.rows.length ? rows : undefined;
}

function buildEchartsOption(
  artifact: VisualArtifact,
  t: TFn,
  compact: boolean,
  coverageHeight: number,
  columnRoles?: ResultColumnRoles,
): EChartsCoreOption | null {
  const chartType = artifact.chart_type;
  if (!chartType || chartType === "kpi" || artifact.rows.length === 0) return null;
  if (!SUPPORTED_CHARTS.has(chartType)) return null;

  if (chartType === "pie") return buildPieOption(artifact, t, coverageHeight);
  if (chartType === "multi_line") return buildLongSeriesOption(artifact, "line", false, t, compact, coverageHeight, columnRoles);
  if (chartType === "stacked_bar" && isLongStackedArtifact(artifact.columns, artifact.binding)) {
    return buildLongSeriesOption(artifact, "bar", true, t, compact, coverageHeight, columnRoles);
  }

  const xColumn = artifact.columns[0];
  if (!xColumn) return null;
  const numericColumns = numericArtifactColumns(artifact.rows, artifact.columns.slice(1), artifact);
  if (numericColumns.length === 0) return null;

  const labels = artifactColumnMembers(artifact.rows, xColumn, artifact.chart_members).map(({ label }) => label);
  const kind = chartType === "h_bar" ? "bar" : chartType === "line" || chartType === "multi_line_wide" ? "line" : "bar";
  const horizontal = chartType === "h_bar";
  const displayRows = chartDisplayRows(artifact);
  const chartRows = artifact.rows.map((row, index) => ({ row, display: displayRows?.[index] }));
  if (horizontal) chartRows.reverse();
  const returnedValues = numericColumns.map((col) => chartRows.map(({ row }) => tableCellValue(row, col)));
  const plotValues = numericColumns.map((col, index) =>
    returnedValues[index]!.map((value) => artifactNumber(value, col, artifact)),
  );
  const stacked = chartType === "stacked_bar";
  const axisValues = stacked ? stackedExtents(plotValues) : plotValues.flat();
  const dualAxis = kind === "line" && needsDualAxis(plotValues);
  // Each series has its own scale; tick alignment must not override its bounds.
  const yAxes = dualAxis
    ? numericColumns.map((col, index) => ({
        type: "value",
        name: prettifyName(col),
        position: index === 0 ? "left" : "right",
        axisLabel: { fontSize: 11 },
        ...valueAxisRange(plotValues[index] ?? []),
      }))
    : [{ type: "value", axisLabel: { fontSize: 11 }, ...valueAxisRange(axisValues) }];

  return {
    animationDuration: 650,
    tooltip: { trigger: "axis", confine: true },
    legend: { type: "scroll", top: 2 },
    // F-037-02: expose a screen-reader description of the chart's type/series/values.
    aria: { enabled: true, label: { description: t("chart.ariaDescription") } },
    grid: {
      top: 54,
      left: horizontal ? 12 : 20,
      right: dualAxis ? 56 : 24,
      // Bug-9921: compact drops the visible dataZoom slider (below), so it
      // does not need the extra bottom margin reserved for that slider.
      bottom: (labels.length > 8 && !horizontal ? (compact ? 48 : 72) : 38) + coverageHeight,
      containLabel: true,
    },
    xAxis: horizontal
      ? { type: "value", axisLabel: { fontSize: 11 }, ...valueAxisRange(axisValues) }
      : {
          type: "category",
          data: labels,
          axisLabel: {
            fontSize: 11,
            rotate: labels.length > 8 ? 35 : 0,
            interval: labels.length > 30 ? "auto" : 0,
          },
          axisTick: { alignWithLabel: true },
        },
    yAxis: horizontal
      ? {
          type: "category",
          data: [...labels].reverse(),
          axisLabel: { fontSize: 11, width: 150, overflow: "truncate" },
        }
      : yAxes,
    // Bug-9921: the compact task pane is short on vertical room and the
    // owner flagged the slider as consuming a large share of a small chart,
    // so compact keeps the "inside" (wheel/pinch/drag) zoom but drops the
    // visible slider strip via ECharts' own dataZoom config rather than
    // shrinking it after the fact.
    dataZoom: labels.length > 12 && !horizontal
      ? compact
        ? [{ type: "inside" }]
        : [{ type: "slider", height: 18, bottom: 12 + coverageHeight }, { type: "inside" }]
      : [],
    series: numericColumns.map((col, index) => ({
      type: kind,
      name: prettifyName(col),
      stack: stacked ? "total" : undefined,
      ...cartesianSeriesData(
        plotValues[index] ?? [],
        returnedValues[index]!,
        displayRows && chartRows.map(({ display }) => tableCellValue(display, col)),
        horizontal,
      ),
      yAxisIndex: dualAxis ? index : undefined,
      smooth: kind === "line",
      showSymbol: labels.length <= 24,
      barMaxWidth: horizontal ? 28 : 44,
      emphasis: { focus: "series" },
      areaStyle: kind === "line" && numericColumns.length === 1 ? { opacity: 0.08 } : undefined,
    })),
  };
}

function buildPieOption(artifact: VisualArtifact, t: TFn, coverageHeight: number): EChartsCoreOption | null {
  const labelCol = artifact.columns[0];
  const valueCol = firstNumericArtifactColumn(artifact.rows, artifact.columns.slice(1), artifact);
  if (!labelCol || !valueCol) return null;
  const returnedValues = artifact.rows.map((row) => tableCellValue(row, valueCol));
  const values = returnedValues.map((value) => artifactNumber(value, valueCol, artifact));
  // An incomplete set cannot describe the whole. The result table retains every row.
  if (!hasCompletePieWeights(values)) return null;
  const displayRows = chartDisplayRows(artifact);
  return {
    animationDuration: 650,
    tooltip: { trigger: "item", confine: true },
    legend: { type: "scroll", top: 2 },
    // F-037-02: expose a screen-reader description of the chart's type/series/values.
    aria: { enabled: true, label: { description: t("chart.ariaDescription") } },
    series: [{
      type: "pie",
      name: prettifyName(valueCol),
      bottom: coverageHeight,
      radius: ["42%", "72%"],
      center: ["50%", "56%"],
      avoidLabelOverlap: true,
      itemStyle: { borderRadius: 4, borderWidth: 2 },
      label: { formatter: "{b}", fontSize: 11 },
      ...pieSeriesData(
        artifactColumnMembers(artifact.rows, labelCol, artifact.chart_members).map(({ label }) => label),
        values,
        returnedValues,
        displayRows?.map((row) => tableCellValue(row, valueCol)),
      ),
    }],
  };
}

function buildLongSeriesOption(
  artifact: VisualArtifact,
  kind: "line" | "bar",
  stacked: boolean,
  t: TFn,
  compact: boolean,
  coverageHeight: number,
  columnRoles?: ResultColumnRoles,
): EChartsCoreOption | null {
  const [xCol, seriesCol] = artifact.columns;
  const valueCol = firstNumericArtifactColumn(artifact.rows, artifact.columns.slice(2), artifact);
  if (!xCol || !seriesCol || !valueCol) return null;
  const displayRows = chartDisplayRows(artifact);

  const grouped = groupArtifactSeries(artifact.rows, xCol, seriesCol, artifact.chart_members, {
    tableRows: artifact.table_rows,
    columnRoles: columnRoles ?? artifact.column_roles,
  });
  if (!grouped) return null;
  const { series, categories } = grouped;
  const labels = categories.map(({ label }) => label);
  const chartSeries = series.map(({ key, label }) => {
    const indexes = categories.map(({ rowIndexes }) => rowIndexes.get(key));
    const rawValues = indexes.map((index) =>
      index === undefined ? undefined : tableCellValue(artifact.rows[index], valueCol),
    );
    const values = rawValues.map((value) => artifactNumber(value, valueCol, artifact));
    return { label, indexes, rawValues, values };
  });
  const seriesData = chartSeries.map(({ values }) => values);
  const longSeriesExtents = stacked ? stackedExtents(seriesData) : seriesData.flat();

  return {
    animationDuration: 650,
    tooltip: { trigger: "axis", confine: true },
    legend: { type: "scroll", top: 2 },
    // F-037-02: expose a screen-reader description of the chart's type/series/values.
    aria: { enabled: true, label: { description: t("chart.ariaDescription") } },
    grid: {
      top: 54,
      left: 20,
      right: 24,
      // Bug-9921: compact drops the visible dataZoom slider (below), so it
      // does not need the extra bottom margin reserved for that slider.
      bottom: (labels.length > 8 ? (compact ? 48 : 72) : 38) + coverageHeight,
      containLabel: true,
    },
    xAxis: {
      type: "category",
      data: labels,
      axisLabel: { fontSize: 11, rotate: labels.length > 8 ? 35 : 0 },
      axisTick: { alignWithLabel: true },
    },
    yAxis: { type: "value", axisLabel: { fontSize: 11 }, ...valueAxisRange(longSeriesExtents) },
    // Bug-9921: same compact dataZoom treatment as buildEchartsOption above
    // — keep "inside" zoom, drop the visible slider strip.
    dataZoom: labels.length > 12
      ? compact
        ? [{ type: "inside" }]
        : [{ type: "slider", height: 18, bottom: 12 + coverageHeight }, { type: "inside" }]
      : [],
    series: chartSeries.map(({ label, indexes, rawValues, values }) => ({
      type: kind,
      name: label,
      stack: stacked ? "total" : undefined,
      ...cartesianSeriesData(
        values,
        rawValues,
        displayRows && indexes.map((rowIndex) =>
          rowIndex === undefined ? undefined : tableCellValue(displayRows[rowIndex], valueCol),
        ),
      ),
      smooth: kind === "line",
      showSymbol: kind === "line" && labels.length <= 24,
      barMaxWidth: 44,
      emphasis: { focus: "series" },
    })),
  };
}

function needsDualAxis(series: (number | null)[][]) {
  const maxima = series.map((values) =>
    Math.max(...values.map((value) => Math.abs(value ?? 0)), 0),
  ).filter((v) => v > 0);
  if (maxima.length < 2) return false;
  return Math.max(...maxima) / Math.min(...maxima) >= 100;
}

function chartTitle(artifact: VisualArtifact, t: TFn) {
  const numeric = numericArtifactColumns(artifact.rows, artifact.columns.slice(1), artifact);
  if (artifact.chart_type === "pie") return t("chart.distribution");
  if (artifact.chart_type?.includes("line")) return t("chart.trend");
  return numeric.map(prettifyName).join(", ") || t("chart.result");
}

function chartHeight(artifact: VisualArtifact) {
  const base = artifact.size === "sm" ? 280 : artifact.size === "lg" ? 440 : 360;
  if (artifact.chart_type === "h_bar") {
    return Math.min(620, Math.max(240, artifact.rows.length * 32 + 72));
  }
  return { xs: Math.max(300, base - 40), sm: base };
}
