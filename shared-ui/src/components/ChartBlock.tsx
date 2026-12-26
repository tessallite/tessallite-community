import { useEffect, useMemo, useRef } from "react";
import { Box, Typography } from "@mui/material";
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
import { CanvasRenderer, SVGRenderer } from "echarts/renderers";
import type { EChartsCoreOption } from "echarts/core";
import { ErrorBoundary } from "./ErrorBoundary";
import {
  buildAutoChartSpec,
  prettifyName,
  ROW_DIMENSION,
  MEASURES_DIMENSION,
  VALUE_SERIES_NAME,
  type AutoChartMetadata,
  type AutoChartSpec,
} from "../utils/chartSpec";
import { chartColors, resolveEchartsThemeName } from "../utils/echartsTheme";
import { useCompactChartHeight } from "../utils/chartLayout";
import { cartesianSeriesData, pieSeriesData } from "../utils/chartTooltip";
import { valueAxisRange } from "../utils/axisBounds";
import { useChatContext } from "../providers/ChatProvider";
import { hasCompletePieWeights } from "../utils/artifactValues";
import { chartCoverageLayout, watchChartCoverage } from "../utils/chartExportCoverage";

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
  CanvasRenderer,
  SVGRenderer,
]);

interface ChartBlockProps {
  rows: Record<string, unknown>[];
  displayRows?: Record<string, string>[];
  numericMetadata?: AutoChartMetadata | null;
  answerPartial?: boolean;
  exportNotice?: string;
  /** Use the same chart projection as a host that handles image export. */
  chartSpec?: AutoChartSpec | null;
  palette?: string;
  echartsTheme?: Record<string, unknown>;
  compact?: boolean;
  /** Hide the chart's image export when the host owns export. */
  showExport?: boolean;
  /** Renderer for this chart instance. */
  renderer?: "canvas" | "svg";
  /**
   * Replaces the computed canvas height. Used by the maximised view, which
   * needs the chart to fill the dialog rather than sit at its inline size.
   * The existing ResizeObserver re-lays the chart out when this changes.
   */
  heightOverride?: number | string;
}

export function ChartBlock({
  rows,
  displayRows,
  numericMetadata,
  answerPartial = false,
  exportNotice,
  chartSpec,
  palette,
  echartsTheme,
  heightOverride,
  compact = false,
  showExport = true,
  renderer = "canvas",
}: ChartBlockProps) {
  const { t } = useChatContext();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  const spec = useMemo(
    () => chartSpec === undefined ? buildAutoChartSpec(rows, undefined, numericMetadata, displayRows) : chartSpec,
    [chartSpec, rows, numericMetadata, displayRows],
  );

  // Bug-6555 — resolve the theme to a stable per-object global name (shared
  // WeakMap resolver) so distinct themes never collide and identical themes
  // never leak the registry. See utils/echartsTheme.ts.
  const themeName = resolveEchartsThemeName(echartsTheme);

  // Bug-9921 — the compact chart height is derived from the pane's visible
  // height (see utils/chartLayout.ts), not a literal, so it adapts as the
  // Excel task pane is resized. No-op when not compact.
  const compactHeight = useCompactChartHeight(compact);

  const coverageLines = useMemo(() => {
    if (!showExport) return [];

    const lines = [];
    if (answerPartial) lines.push(t("resultCompleteness.partialLabel"));
    if (exportNotice) lines.push(exportNotice);
    if (spec?.truncated) {
      lines.push(t("chart.truncated", {
        count: String(spec.truncated.shown),
        total: String(spec.truncated.total),
      }));
    }
    if (spec?.omittedMeasures) lines.push(t("chart.omittedMeasures"));
    return lines;
  }, [answerPartial, exportNotice, showExport, spec, t]);

  const option = useMemo<EChartsCoreOption | null>(() => {
    if (!spec || spec.kind === "metric") return null;

    const coverage = showExport ? chartCoverageLayout(coverageLines, !answerPartial) : undefined;
    const coverageHeight = coverage?.height ?? 0;

    // Bug-7385: labels/series-name sentinels from the i18n-free spec builder
    // are localized here, at the one place that has `t()`.
    const displayLabels =
      spec.dimension === ROW_DIMENSION
        ? spec.labels.map((n) => t("chart.rowLabel", { n }))
        : spec.labels;
    const displaySeriesName = (name: string | undefined) =>
      name === VALUE_SERIES_NAME ? t("chart.valueSeriesName") : name;

    const base = {
      color: chartColors(palette),
      animationDuration: 650,
      // F-037-02: enable ECharts' built-in ARIA so the canvas chart exposes a
      // screen-reader description of its type, series, and values instead of
      // being an opaque image. The label option gives the description a
      // localized lead-in; ECharts appends the data summary.
      aria: {
        enabled: true,
        label: { description: [t("chart.ariaDescription"), ...coverageLines].join(" ") },
      },
      tooltip: {
        trigger: spec.kind === "pie" ? "item" : "axis",
        confine: true,
      },
      legend: { top: 0, type: "scroll" },
      ...(coverage && { title: coverage.title }),
      ...(showExport && {
        toolbox: { right: 0, feature: { saveAsImage: { title: t("chart.exportTitle") } } },
      }),
    } satisfies EChartsCoreOption;

    if (spec.kind === "pie") {
      const series = spec.series[0];
      if (!series || !hasCompletePieWeights(series.values)) return null;
      return {
        ...base,
        series: [
          {
            type: "pie",
            name: displaySeriesName(series.name),
            bottom: coverageHeight,
            radius: ["42%", "72%"],
            center: ["50%", "56%"],
            avoidLabelOverlap: true,
            itemStyle: { borderRadius: 4, borderWidth: 2 },
            label: { formatter: "{b}" },
            ...pieSeriesData(displayLabels, series.values, series.returnedValues, series.displayValues),
          },
        ],
      };
    }

    if (spec.kind === "hbar") {
      return {
        ...base,
        grid: {
          top: 32,
          left: 8,
          right: 24,
          bottom: 16 + coverageHeight,
          containLabel: true,
        },
        yAxis: {
          type: "category",
          data: [...displayLabels].reverse(),
          axisLabel: { fontSize: 11, width: 140, overflow: "truncate" },
          axisTick: { alignWithLabel: true },
        },
        xAxis: { type: "value", ...valueAxisRange(spec.series.flatMap((s) => s.values)) },
        series: spec.series.map((s) => ({
          type: "bar",
          name: displaySeriesName(s.name),
          ...cartesianSeriesData(
            [...s.values].reverse(), [...s.returnedValues].reverse(), s.displayValues?.slice().reverse(), true,
          ),
          barMaxWidth: 28,
          emphasis: { focus: "series" },
        })),
      };
    }

    return {
      ...base,
      grid: {
        top: 52,
        left: 16,
        right: 24,
        // Bug-9921: compact drops the visible dataZoom slider (below), so it
        // does not need the extra bottom margin reserved for that slider.
        bottom: (spec.labels.length > 8 ? (compact ? 48 : 72) : 40) + coverageHeight,
        containLabel: true,
      },
      xAxis: {
        type: "category",
        data: displayLabels,
        axisLabel: {
          rotate: spec.labels.length > 8 ? 35 : 0,
          interval: spec.labels.length > 30 ? "auto" : 0,
        },
        axisTick: { alignWithLabel: true },
      },
      yAxis: { type: "value", ...valueAxisRange(spec.series.flatMap((s) => s.values)) },
      // Bug-9921: the compact task pane is short on vertical room and the
      // owner flagged the slider as consuming a large share of a small
      // chart, so compact keeps the "inside" (wheel/pinch/drag) zoom but
      // drops the visible slider strip via ECharts' own dataZoom config
      // rather than shrinking it after the fact.
      dataZoom:
        spec.labels.length > 8
          ? compact
            ? [{ type: "inside" }]
            : [
                { type: "slider", height: 18, bottom: 12 + coverageHeight },
                { type: "inside" },
              ]
          : [],
      series: spec.series.map((s) => ({
        type: spec.kind,
        name: displaySeriesName(s.name),
        ...cartesianSeriesData(s.values, s.returnedValues, s.displayValues),
        smooth: spec.kind === "line",
        showSymbol: spec.labels.length <= 24,
        connectNulls: false,
        barMaxWidth: 44,
        areaStyle:
          spec.kind === "line" && spec.series.length === 1
            ? { opacity: 0.08 }
            : undefined,
        emphasis: { focus: "series" },
      })),
    };
  }, [spec, t, compact, showExport, coverageLines, answerPartial, palette]);

  useEffect(() => {
    if (!containerRef.current || !option) return;

    const chart =
      chartRef.current ??
      echarts.init(containerRef.current, themeName, { renderer });
    chartRef.current = chart;
    chart.setOption(option, true);

    const stopWatchingCoverage = showExport && !answerPartial
      ? watchChartCoverage(chart, coverageLines, t("resultCompleteness.partialLabel"))
      : undefined;

    const resizeObserver = new ResizeObserver(() => chart.resize());
    resizeObserver.observe(containerRef.current);

    return () => {
      resizeObserver.disconnect();
      stopWatchingCoverage?.();
    };
  }, [option, renderer, themeName, showExport, answerPartial, coverageLines, t]);

  // ECharts applies a theme only when an instance is created, so a new
  // renderer or theme (the workspace switching light/dark) replaces the
  // instance; the effect above then re-creates it with the current option.
  useEffect(() => {
    return () => {
      chartRef.current?.dispose();
      chartRef.current = null;
    };
  }, [renderer, themeName]);

  if (!spec || !option) return null;

  return (
    <ErrorBoundary>
      <Box
        sx={{
          mt: compact ? 0 : 1.5,
          border: compact ? 0 : 1,
          borderColor: "divider",
          borderRadius: compact ? 0 : 1,
          bgcolor: "background.paper",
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
            <Typography
              variant="caption"
              color="text.secondary"
              fontWeight={600}
            >
              {spec.kind === "pie"
                ? t("chart.distribution")
                : spec.kind === "line"
                  ? t("chart.trend")
                  : spec.dimension === MEASURES_DIMENSION
                    ? t("chart.measuresDimension")
                    : spec.dimension === ROW_DIMENSION
                      ? t("chart.rowsDimension")
                      : prettifyName(spec.dimension)}
            </Typography>
            {!showExport && spec.truncated && (
              <Typography variant="caption" color="text.disabled">
                {t("chart.truncated", {
                  count: String(spec.truncated.shown),
                  total: String(spec.truncated.total),
                })}
              </Typography>
            )}
          </Box>
        )}
        {compact && !showExport && spec.truncated && (
          <Typography sx={{ px: 1, pt: 0.25, fontSize: 9, color: "text.disabled" }}>
            {t("chart.truncated", {
              count: String(spec.truncated.shown),
              total: String(spec.truncated.total),
            })}
          </Typography>
        )}
        {!showExport && spec.omittedMeasures && (
          <Typography variant="caption" color="text.secondary" sx={{ px: 1.25 }}>
            {t("chart.omittedMeasures")}
          </Typography>
        )}
        <Box
          ref={containerRef}
          role="img"
          aria-label={t("chart.ariaLabel", {
            title:
              spec.kind === "pie"
                ? t("chart.distribution")
                : spec.kind === "line"
                  ? t("chart.trend")
                  : spec.dimension === MEASURES_DIMENSION
                    ? t("chart.measuresDimension")
                    : spec.dimension === ROW_DIMENSION
                      ? t("chart.rowsDimension")
                      : prettifyName(spec.dimension),
          })}
          sx={{
            height:
              heightOverride ??
              (spec.kind === "hbar"
                ? Math.min(
                    600,
                    Math.max(
                      compact ? compactHeight : 200,
                      spec.labels.length * 32 + 48,
                    ),
                  )
                : compact
                  ? compactHeight
                  : { xs: 300, sm: 360 }),
            width: "100%",
            minWidth: 0,
          }}
        />
      </Box>
    </ErrorBoundary>
  );
}
