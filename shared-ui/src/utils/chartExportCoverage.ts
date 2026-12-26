import type { ECharts } from "echarts/core";

export function hasChartSelection(chart: ECharts): boolean {
  const { legend, dataZoom } = chart.getOption() as {
    legend?: { selected?: Record<string, boolean> }[];
    dataZoom?: { start?: number; end?: number }[];
  };
  return Boolean(
    legend?.some(({ selected }) => Object.values(selected ?? {}).includes(false)) ||
    dataZoom?.some(({ start = 0, end = 100 }) => start > 0 || end < 100),
  );
}

export function chartCoverageLayout(lines: readonly string[], canFilter: boolean) {
  return {
    // Reserve space for a caption that can appear after legend or zoom changes.
    height: (lines.length + Number(canFilter)) * 15 + 10,
    title: {
      text: lines.join("\n"),
      left: 4,
      bottom: 0,
      textStyle: { fontSize: 11, lineHeight: 15, fontWeight: "normal" },
    },
  };
}

export function watchChartCoverage(chart: ECharts, lines: readonly string[], partialLabel: string) {
  const update = () => {
    const visibleLines = hasChartSelection(chart) ? [partialLabel, ...lines] : lines;
    chart.setOption({ title: { text: visibleLines.join("\n") } });
  };
  chart.on("legendselectchanged", update);
  chart.on("datazoom", update);
  return () => {
    chart.off("legendselectchanged", update);
    chart.off("datazoom", update);
  };
}
