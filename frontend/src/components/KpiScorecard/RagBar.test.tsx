import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { init, type EChartsOption } from "echarts";
import ReactECharts from "echarts-for-react";
import BulletChart from "./BulletChart";
import RagBar from "./RagBar";
import type { KpiThresholdBand } from "../../api/types";
import { palette } from "../../theme/tokens";

function rectFor(chart: ReturnType<typeof init>, fill: string) {
  const shape = chart.getZr().storage.getDisplayList(true)
    .find((item) => "style" in item && item.style.fill === fill);
  if (!shape) throw new Error(`No rendered shape with fill ${fill}`);
  const rect = shape.getBoundingRect().clone();
  const transform = shape.getComputedTransform();
  if (transform) rect.applyTransform(transform);
  return rect;
}

describe("RagBar", () => {
  it("renders an SVG", () => {
    const { container } = render(<RagBar value={50} />);
    expect(container.querySelector("svg")).toBeTruthy();
  });

  it("renders without crashing when value is null", () => {
    const { container } = render(<RagBar value={null} />);
    expect(container.querySelector("svg")).toBeTruthy();
  });

  it("renders with custom 2-band layout", () => {
    const bands: KpiThresholdBand[] = [
      { label: "Fail", color: "#d32f2f", min: 0, max: 50 },
      { label: "Pass", color: "#2e7d32", min: 50, max: 100 },
    ];
    const { container } = render(<RagBar value={75} bands={bands} />);
    expect(container.querySelector("svg")).toBeTruthy();
  });

  it("renders with custom 5-band layout", () => {
    const bands: KpiThresholdBand[] = [
      { label: "A", color: "#d32f2f", min: 0, max: 20 },
      { label: "B", color: "#ef6c00", min: 20, max: 40 },
      { label: "C", color: "#ed6c02", min: 40, max: 60 },
      { label: "D", color: "#66bb6a", min: 60, max: 80 },
      { label: "E", color: "#2e7d32", min: 80, max: 100 },
    ];
    const { container } = render(<RagBar value={55} bands={bands} />);
    expect(container.querySelector("svg")).toBeTruthy();
  });

  it("renders with custom dimensions", () => {
    const { container } = render(<RagBar value={50} width={300} height={24} />);
    expect(container.querySelector("svg")).toBeTruthy();
  });
});

it.each([
  { Chart: RagBar, lower: null, edge: -0.2, upper: null, value: -0.1, bandIndex: 1 },
  { Chart: RagBar, lower: 40, edge: 60, upper: 100, value: 70, bandIndex: 1 },
  { Chart: BulletChart, lower: null, edge: -0.2, upper: null, value: -0.1, bandIndex: 1 },
  ...[RagBar, BulletChart].flatMap((Chart) => [
    { Chart, lower: null, edge: 0, upper: null, value: -0.1, bandIndex: 0 },
    { Chart, lower: null, edge: 0, upper: null, value: 0, bandIndex: 1 },
    { Chart, lower: null, edge: 0, upper: null, value: 0.1, bandIndex: 1 },
    { Chart, lower: null, edge: 0.8, upper: null, value: 1.5, bandIndex: 1 },
    { Chart, lower: 0, edge: 0.8, upper: 1, value: -0.2, bandIndex: null },
    { Chart, lower: 0, edge: 0.8, upper: 1, value: 1, bandIndex: null, nearOuterEdge: true },
    { Chart, lower: 0, edge: 0.8, upper: 1, value: 1.2, bandIndex: null },
    { Chart, lower: 0.8, edge: 0.9, upper: 1, value: 0.7999999999999999, bandIndex: null, nearOuterEdge: true },
    { Chart, lower: 0.8, edge: 0.9, upper: 1, value: 0.8, bandIndex: 0 },
    { Chart, lower: 0.8, edge: 0.9, upper: 1, value: 1.0000000000000002, bandIndex: null, nearOuterEdge: true },
    { Chart, lower: 1, edge: 1.0000000000000002, upper: 1.0000000000000004, value: 1.0000000000000004, bandIndex: null, nearOuterEdge: true },
  ]),
])("$Chart.name aligns score $value with its track region at the $edge split", (testCase) => {
  const { Chart, lower, edge, upper, value, bandIndex } = testCase;
  const nearOuterEdge = "nearOuterEdge" in testCase && testCase.nearOuterEdge;
  const bands = [
    { label: "Missed", color: "#b31023", min: lower, max: edge },
    { label: "Met", color: "#278e33", min: edge, max: upper },
  ];
  let option: EChartsOption | undefined;
  const renderWrapper = ReactECharts.prototype.render;
  const renderChart = vi.spyOn(ReactECharts.prototype, "render").mockImplementation(function (this: ReactECharts) {
    option = this.props.option;
    return renderWrapper.call(this);
  });
  const chart = init(null, undefined, { renderer: "svg", ssr: true, width: 240, height: 60 });
  try {
    render(<Chart bands={bands} value={value} />);
    chart.setOption({ ...option, animation: false });
    const missed = rectFor(chart, bands[0].color);
    const met = rectFor(chart, bands[1].color);
    const edgeX = Number(chart.convertToPixel({ xAxisIndex: 0 }, edge));
    expect(missed.width).toBeGreaterThan(0);
    expect(met.width).toBeGreaterThan(0);
    expect(Math.abs(missed.x + missed.width - edgeX)).toBeLessThan(1);
    expect(Math.abs(met.x - edgeX)).toBeLessThan(1);
    const indicator = rectFor(chart, palette.charcoal);
    const indicatorX = indicator.x + indicator.width * (Chart === BulletChart ? 1 : 0.5);
    const valueX = Number(chart.convertToPixel({ xAxisIndex: 0 }, value));
    if (!nearOuterEdge) expect(indicatorX).toBeCloseTo(valueX);
    const belowBands = lower !== null && value < lower;
    const matched = bandIndex === null ? rectFor(chart, palette.slateBorder) : [missed, met][bandIndex];
    expect(indicatorX).toBeGreaterThanOrEqual(matched.x - 0.005);
    expect(indicatorX).toBeLessThan(matched.x + matched.width);
    if (bandIndex === null) {
      const neutralEdgeX = belowBands ? matched.x + matched.width : matched.x;
      const bandEdge = belowBands ? lower : upper;
      if (bandEdge === null) throw new Error("A neutral region must start at a finite band edge");
      const bandEdgeX = Number(chart.convertToPixel({ xAxisIndex: 0 }, bandEdge));
      expect(Math.abs(neutralEdgeX - bandEdgeX)).toBeLessThan(1);
      if (nearOuterEdge) {
        expect(belowBands ? neutralEdgeX - indicatorX : indicatorX - neutralEdgeX).toBeGreaterThan(1);
      }
    }
    if (Chart === BulletChart) {
      const firstRange = belowBands ? matched : missed;
      expect(Math.abs(indicator.x - firstRange.x)).toBeLessThan(1);
    }
  } finally {
    chart.dispose();
    renderChart.mockRestore();
  }
});

it.each([RagBar, BulletChart].flatMap((Chart) => [
  { Chart, edges: [0.8, 1], value: 1_000_000, saturation: undefined },
  { Chart, edges: [5e299, 9e299], value: 1e300, saturation: "above" as const },
  { Chart, edges: [-9e299, -5e299], value: -1e300, saturation: "below" as const },
]))("$Chart.name keeps status bands readable for an extreme score at $value", ({ Chart, edges, value, saturation }) => {
  const bands = [
    { label: "Missed", color: "#D32F2F", min: null, max: edges[0] },
    { label: "Near", color: "#F57C00", min: edges[0], max: edges[1] },
    { label: "Met", color: "#388E3C", min: edges[1], max: null },
  ];
  let option: EChartsOption | undefined;
  const renderWrapper = ReactECharts.prototype.render;
  const renderChart = vi.spyOn(ReactECharts.prototype, "render").mockImplementation(function (this: ReactECharts) {
    option = this.props.option;
    return renderWrapper.call(this);
  });
  const chart = init(null, undefined, { renderer: "svg", ssr: true, width: 240, height: 60 });
  try {
    render(<Chart bands={bands} value={value} saturation={saturation} />);
    if (!saturation) {
      expect(screen.getByRole("img", { name: /1,000,000 is beyond the chart scale/ })).toBeInTheDocument();
    }
    chart.setOption({ ...option, animation: false });
    const missed = rectFor(chart, bands[0].color);
    const near = rectFor(chart, bands[1].color);
    const met = rectFor(chart, bands[2].color);
    expect(missed.width).toBeGreaterThan(20);
    expect(near.width).toBeGreaterThan(20);
    const markers = chart.getZr().storage.getDisplayList(true).filter(
      (item) => "style" in item && item.style.fill === palette.charcoal && item.style.stroke === palette.white,
    );
    expect(markers).toHaveLength(1);
    const marker = markers[0];
    const bounds = marker.getBoundingRect().clone();
    const transform = marker.getComputedTransform();
    if (transform) bounds.applyTransform(transform);
    const trackEnd = saturation === "below" ? missed.x : met.x + met.width;
    expect(Math.abs(bounds.x + bounds.width / 2 - trackEnd)).toBeLessThan(1);
  } finally {
    chart.dispose();
    renderChart.mockRestore();
  }
});
