import { useMemo } from "react";
import ReactECharts from "echarts-for-react";
import type { KpiPlotBand, KpiThresholdBand } from "../../api/types";
import { ui, palette } from "../../theme/tokens";
import { useChartTheme } from "../../theme/echartsTheme";
import { useT } from "../../i18n";
import { bandBoundaryLabels, bandTrackOverflowMarker, deriveBandTrack, formatTrackScore, trackRangeSeries } from "./chartUtils";

interface Props {
  value: number | null;
  label?: string;
  bands?: KpiPlotBand[];
  score?: string | null;
  saturation?: "below" | "above" | null;
  scaleExponent?: number | null;
  width?: number;
  height?: number;
}

export default function RagBar({
  value,
  score,
  saturation,
  scaleExponent,
  bands,
  width = 220,
  height = 40,
}: Props) {
  const chartTheme = useChartTheme();
  const t = useT();
  // F-017-18 (Bug-852 regression): i18n-computed default band labels.
  const defaultBands = useMemo<KpiThresholdBand[]>(
    () => [
      { label: t("kpiScorecard.poor"), color: ui.red, min: 0, max: 33 },
      { label: t("kpiScorecard.warning"), color: "#ed6c02", min: 33, max: 67 },
      { label: t("kpiScorecard.good"), color: ui.green, min: 67, max: 100 },
    ],
    [t],
  );
  const effectiveBands = bands && bands.length > 0 ? bands : defaultBands;
  const { scaleMin, scaleMax, position, ranges, overflow } = useMemo(
    () => deriveBandTrack(effectiveBands, value, saturation),
    [effectiveBands, value, saturation],
  );
  const labels = useMemo(
    () => bandBoundaryLabels(effectiveBands, scaleMin, scaleMax, scaleExponent),
    [effectiveBands, scaleMin, scaleMax, scaleExponent],
  );
  const option = useMemo(
    () => ({
      grid: { left: 6, right: 6, top: 2, bottom: 18 },
      xAxis: {
        type: "value" as const,
        min: scaleMin,
        max: scaleMax,
        show: true,
        axisLine: { show: false },
        axisTick: {
          show: true,
          length: 3,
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
          ...trackRangeSeries(ranges.map((range, index) => ({
            ...range,
            radius: [
              index === 0 ? 5 : 0,
              index === ranges.length - 1 ? 5 : 0,
              index === ranges.length - 1 ? 5 : 0,
              index === 0 ? 5 : 0,
            ],
          })), 0.9),
          animation: false,
        },
        ...(overflow && position !== null ? [bandTrackOverflowMarker(position, overflow)] : []),
        ...(position !== null && !overflow
          ? [
              {
                type: "scatter" as const,
                data: [[position, 0]],
                symbol: "diamond",
                symbolSize: 14,
                itemStyle: {
                  color: chartTheme.colors.charcoal,
                  borderColor: palette.white,
                  borderWidth: 2,
                  shadowBlur: 4,
                  shadowColor: "rgba(0,0,0,0.15)",
                },
                z: 20,
                silent: true,
                animationDuration: 600,
              },
            ]
          : []),
      ],
      tooltip: { show: false },
    }),
    [labels, overflow, position, ranges, scaleMin, scaleMax, chartTheme.colors],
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
