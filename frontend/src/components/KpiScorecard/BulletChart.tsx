import { useMemo } from "react";
import ReactECharts from "echarts-for-react";
import type { KpiPlotBand, KpiThresholdBand } from "../../api/types";
import { ui, palette } from "../../theme/tokens";
import { useChartTheme } from "../../theme/echartsTheme";
import { useT } from "../../i18n";
import { bandBoundaryLabels, bandTrackOverflowMarker, deriveBandTrack, formatTrackScore, trackRangeSeries } from "./chartUtils";

interface Props {
  value: number | null;
  target?: number | null;
  label?: string;
  bands?: KpiPlotBand[];
  score?: string | null;
  saturation?: "below" | "above" | null;
  scaleExponent?: number | null;
  width?: number;
  height?: number;
}

export default function BulletChart({
  value,
  score,
  saturation,
  scaleExponent,
  target,
  bands,
  width = 240,
  height = 58,
}: Props) {
  const chartTheme = useChartTheme();
  const t = useT();
  // F-017-18 (Bug-852 regression): i18n-computed default band labels.
  const defaultBands = useMemo<KpiThresholdBand[]>(
    () => [
      { label: t("kpiScorecard.poor"), color: ui.red, min: 0, max: 40 },
      { label: t("kpiScorecard.warning"), color: "#ed6c02", min: 40, max: 70 },
      { label: t("kpiScorecard.good"), color: ui.green, min: 70, max: 100 },
    ],
    [t],
  );
  const effectiveBands = bands && bands.length > 0 ? bands : defaultBands;
  const { scaleMin, scaleMax, position, ranges, overflow } = useMemo(
    () => deriveBandTrack(effectiveBands, value, saturation),
    [effectiveBands, value, saturation],
  );
  const clampedTarget =
    target !== null && target !== undefined
      ? Math.max(scaleMin, Math.min(scaleMax, target))
      : null;
  const labels = useMemo(
    () => bandBoundaryLabels(effectiveBands, scaleMin, scaleMax, scaleExponent),
    [effectiveBands, scaleMin, scaleMax, scaleExponent],
  );
  const option = useMemo(
    () => ({
      grid: { left: 8, right: 10, top: 8, bottom: 20 },
      xAxis: {
        type: "value" as const,
        min: scaleMin,
        max: scaleMax,
        // Band-boundary readings printed beneath the track (ticks + labels
        // pinned exactly to the band edges via customValues).
        axisLine: { show: false },
        axisTick: {
          show: true,
          length: 4,
          customValues: [...labels.keys()],
          lineStyle: { color: palette.slateBorder },
        },
        axisLabel: {
          show: true,
          fontSize: 9,
          color: chartTheme.colors.textSecondary,
          margin: 5,
          customValues: [...labels.keys()],
          formatter: (v: number) => labels.get(v) ?? "",
        },
        splitLine: { show: false },
      },
      yAxis: {
        type: "category" as const,
        data: [""],
        show: false,
      },
      series: [
        {
          ...trackRangeSeries(ranges, 0.64, { opacity: 0.5, stroke: palette.white, lineWidth: 1 }),
          animation: false,
        },
        // Boundary separators on the track for crisp band edges.
        {
          type: "scatter" as const,
          data: [[scaleMin, 0]],
          symbolSize: 0,
          markLine: {
            silent: true,
            symbol: "none",
            lineStyle: { color: palette.white, width: 1.5, type: "solid" as const },
            label: { show: false },
            data: [...labels.keys()]
              .filter((b) => b > scaleMin && b < scaleMax)
              .map((b) => ({ xAxis: b })),
          },
          silent: true,
          animation: false,
          z: 5,
        },
        // The bullet itself — a dark bar clearly riding over the bands.
        {
          ...trackRangeSeries([{
            min: scaleMin,
            max: position ?? scaleMin,
            color: chartTheme.colors.charcoal,
            radius: [3, 3, 3, 3],
          }], 0.34, {
            shadowBlur: 3,
            shadowColor: "rgba(15,23,42,0.25)",
            shadowOffsetY: 1,
          }),
          animationDuration: 800,
          animationEasing: "cubicOut" as const,
          z: 10,
        },
        ...(overflow && position !== null ? [bandTrackOverflowMarker(position, overflow)] : []),
        ...(clampedTarget !== null
          ? [
              {
                type: "scatter" as const,
                data: [[clampedTarget, 0]],
                symbol: "rect",
                symbolSize: [3, height * 0.55],
                itemStyle: {
                  color: ui.red,
                  borderColor: palette.white,
                  borderWidth: 1,
                },
                z: 20,
                silent: true,
              },
            ]
          : []),
      ],
      tooltip: { show: false },
    }),
    [clampedTarget, height, labels, overflow, position, ranges, scaleMin, scaleMax, chartTheme.colors],
  );

  const chart = (
    <ReactECharts
      option={option}
      theme={chartTheme.theme}
      style={{ width, height }}
      opts={{ renderer: "svg" }}
      notMerge
    />
  );
  if (!overflow || value === null) return chart;
  const description = t("kpiScorecard.scoreOutsideTrack", {
    score: formatTrackScore(score, value, scaleExponent),
  });
  return <div role="img" aria-label={description} title={description} style={{ width, height }}>{chart}</div>;
}
