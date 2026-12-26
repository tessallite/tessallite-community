import { useMemo } from "react";
import ReactECharts from "echarts-for-react";
import type { KpiPlotBand, KpiThresholdBand } from "../../api/types";
import { ui } from "../../theme/tokens";
import { useChartTheme } from "../../theme/echartsTheme";
import { useT } from "../../i18n";
import { bandBoundaryLabels, deriveScale, formatTrackScore } from "./chartUtils";

interface Props {
  value: number | null;
  label?: string;
  bands?: KpiPlotBand[];
  score?: string | null;
  scaleExponent?: number | null;
  statusColor?: string | null;
  size?: number;
  showDetail?: boolean;
}

export function bandsToAxisLine(
  bands: KpiThresholdBand[],
  scaleMin: number,
  scaleMax: number,
): [number, string][] {
  const range = scaleMax - scaleMin;
  if (range <= 0) return [[1, ui.green]];
  const sorted = [...bands].sort(
    (a, b) => (a.min ?? scaleMin) - (b.min ?? scaleMin),
  );
  return sorted.map((b) => [
    Math.min(1, Math.max(0, ((b.max ?? scaleMax) - scaleMin) / range)),
    b.color,
  ]);
}

export function statusColor(
  normalisedValue: number,
  axisLine: [number, string][],
): string {
  // F-017-06: bands use the backend [min, max) convention — a value exactly on
  // a band's upper boundary belongs to the NEXT band, not the one ending there.
  // Each axisLine stop is a band's normalised upper edge, so use strict `<` for
  // every stop except the last (the open-ended top band), which catches the
  // clamped at-max needle. This makes a value meeting the target read green,
  // agreeing with the status badge.
  for (let i = 0; i < axisLine.length; i++) {
    const [threshold, color] = axisLine[i];
    const isLast = i === axisLine.length - 1;
    if (isLast || normalisedValue < threshold) return color;
  }
  return axisLine[axisLine.length - 1]?.[1] ?? ui.green;
}

export default function GaugeChart({
  value,
  score,
  scaleExponent,
  label,
  bands,
  statusColor: authoritativeColor,
  size = 150,
  showDetail = true,
}: Props) {
  const chartTheme = useChartTheme();
  const t = useT();
  // F-017-18 (Bug-852 regression): default band labels are i18n-computed, not
  // hardcoded English. Labels feed the legend/tooltip; colours feed the arc.
  const defaultBands = useMemo<KpiThresholdBand[]>(
    () => [
      { label: t("kpiScorecard.poor"), color: ui.red, min: 0, max: 40 },
      { label: t("kpiScorecard.warning"), color: "#ed6c02", min: 40, max: 70 },
      { label: t("kpiScorecard.good"), color: ui.green, min: 70, max: 100 },
    ],
    [t],
  );
  const effectiveBands = bands && bands.length > 0 ? bands : defaultBands;
  const { scaleMin, scaleMax } = useMemo(
    () => deriveScale(effectiveBands),
    [effectiveBands],
  );
  const range = scaleMax - scaleMin;

  const axisLine = useMemo(
    () => bandsToAxisLine(effectiveBands, scaleMin, scaleMax),
    [effectiveBands, scaleMin, scaleMax],
  );

  // Exact band-boundary score readings (not even gradations) so each band's
  // edge is labelled around the arc.
  const boundaries = useMemo(
    () => bandBoundaryLabels(effectiveBands, scaleMin, scaleMax, scaleExponent),
    [effectiveBands, scaleMin, scaleMax, scaleExponent],
  );

  const plotValue =
    value !== null ? Math.max(scaleMin, Math.min(scaleMax, value)) : scaleMin;
  const normalised = range > 0 ? (plotValue - scaleMin) / range : 0;

  const valColor = useMemo(
    // Normalization can collapse a just-below-boundary coordinate onto the
    // boundary. The model service's exact classification owns the colour.
    () => (value !== null ? authoritativeColor ?? statusColor(normalised, axisLine) : "#9e9e9e"),
    [value, authoritativeColor, normalised, axisLine],
  );

  const cardScale = size <= 340;
  const arcWidth = cardScale ? Math.max(10, Math.round(size * 0.075)) : 16;
  const pointerWidth = cardScale ? Math.max(4, Math.round(size * 0.035)) : 7;
  const detailFontSize = cardScale ? Math.max(20, Math.round(size * 0.16)) : 26;
  const detailLineHeight = cardScale ? Math.round(detailFontSize * 1.12) : 32;

  const formattedValue = value === null ? "—" : formatTrackScore(score, value, scaleExponent);

  // Place each band-boundary reading at its exact angular position around the
  // arc. The gauge sweeps startAngle 210deg -> endAngle -30deg (240deg span).
  const boundaryGraphics = useMemo(() => {
    if (range <= 0) return [];
    const chartH = size * (cardScale ? 0.66 : 0.72);
    const cx = size * 0.5;
    const cy = chartH * (cardScale ? 0.6 : 0.58);
    const rRef = Math.min(size, chartH) / 2;
    const r = (cardScale ? 0.84 : 0.88) * rRef;
    const rOuter = r + arcWidth * 0.5 + (cardScale ? 9 : 12);
    return Array.from(boundaries, ([v, text]) => {
      const n = (v - scaleMin) / range;
      const ang = ((210 - n * 240) * Math.PI) / 180;
      return {
        type: "text" as const,
        left: cx + rOuter * Math.cos(ang),
        top: cy - rOuter * Math.sin(ang),
        z: 50,
        style: {
          text,
          textAlign: "center" as const,
          textVerticalAlign: "middle" as const,
          fontSize: cardScale ? 8.5 : 10,
          fontWeight: 600,
          fill: chartTheme.colors.textSecondary,
        },
      };
    });
  }, [boundaries, scaleMin, range, size, cardScale, arcWidth, chartTheme.colors]);

  const option = useMemo(
    () => ({
      graphic: boundaryGraphics,
      series: [
        {
          type: "gauge",
          startAngle: 210,
          endAngle: -30,
          radius: cardScale ? "84%" : "88%",
          center: ["50%", cardScale ? "60%" : "58%"],
          min: scaleMin,
          max: scaleMax,
          splitNumber: cardScale ? 4 : 5,
          animationEasing: "elasticOut",
          animationDuration: 1500,
          pointer: {
            show: value !== null,
            icon: "path://M12.8,0.7l12,40.1H0.7L12.8,0.7z",
            length: cardScale ? "46%" : "52%",
            width: pointerWidth,
            offsetCenter: [0, "-10%"],
            itemStyle: {
              color: valColor,
              shadowBlur: cardScale ? 2 : 6,
              shadowColor: "rgba(0,0,0,0.12)",
              shadowOffsetY: cardScale ? 1 : 2,
            },
          },
          // Progress fill is intentionally disabled: this gauge renders RAG
          // threshold bands on the axis line, and a single-colour progress arc
          // (drawn min -> value at the same width) overpaints those bands —
          // making a high value in the worst band colour the entire dial. The
          // needle/pointer indicates the value position over the visible bands.
          progress: {
            show: false,
          },
          axisLine: {
            roundCap: true,
            lineStyle: {
              width: arcWidth,
              color: axisLine,
            },
          },
          // The even-gradation axis ticks/labels are suppressed; band-boundary
          // readings are drawn exactly via the `graphic` overlay below (ECharts
          // gauge axes do not support custom tick positions).
          axisTick: { show: false },
          splitLine: { show: false },
          axisLabel: { show: false },
          anchor: {
            show: true,
            showAbove: true,
            size: cardScale ? Math.max(8, Math.round(size * 0.06)) : 12,
            itemStyle: {
              borderWidth: cardScale ? 2 : 2.5,
              borderColor: valColor,
              shadowBlur: cardScale ? 1 : 4,
              shadowColor: "rgba(0,0,0,0.12)",
            },
          },
          detail: {
            show: showDetail,
            offsetCenter: [0, cardScale ? "34%" : "38%"],
            formatter: `{big|${formattedValue}}`,
            rich: {
              big: {
                fontSize: detailFontSize,
                fontWeight: 800,
                fontFamily: "'Inter', system-ui, sans-serif",
                color: chartTheme.colors.charcoal,
                lineHeight: detailLineHeight,
              },
            },
          },
          data: [
            {
              value: plotValue,
              name: label ?? "",
              title: {
                show: Boolean(label),
                offsetCenter: [0, cardScale ? "78%" : "82%"],
                fontSize: 10,
                fontWeight: 600,
                color: chartTheme.colors.textSecondary,
              },
            },
          ],
        },
      ],
    }),
    [
      arcWidth,
      cardScale,
      detailFontSize,
      detailLineHeight,
      plotValue,
      value,
      axisLine,
      valColor,
      label,
      pointerWidth,
      showDetail,
      size,
      scaleMin,
      scaleMax,
      formattedValue,
      chartTheme.colors,
      boundaryGraphics,
    ],
  );

  return (
    <ReactECharts
      option={option}
      theme={chartTheme.theme}
      style={{ width: size, height: cardScale ? size * 0.66 : size * 0.72 }}
      opts={{ renderer: "svg" }}
      notMerge
    />
  );
}
