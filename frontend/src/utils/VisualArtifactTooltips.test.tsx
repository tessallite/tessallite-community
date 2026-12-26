import { render, screen } from "@testing-library/react";
import { getInstanceByDom } from "echarts/core";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VisualArtifactBlock, type VisualArtifact } from "@tessallite/shared-ui/components/VisualArtifactBlock";
import { DataTableBlock } from "@tessallite/shared-ui/components/DataTableBlock";
import { ChartBlock } from "@tessallite/shared-ui/components/ChartBlock";

vi.mock("@tessallite/shared-ui/providers/ChatProvider", () => ({
  useChatContext: () => ({ t: (key: string) => key }),
}));

beforeEach(() => {
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(640);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(360);
});
afterEach(() => vi.restoreAllMocks());

function renderChart(artifact: Omit<VisualArtifact, "kind" | "renderer">) {
  render(<VisualArtifactBlock artifact={{
    kind: "tessallite.visual.v1",
    renderer: "echarts",
    ...artifact,
  }} />);
  const chartElement = screen.getByRole("img");
  const chart = getInstanceByDom(chartElement)!;
  chart.setOption({ animation: false });
  return { chart, chartElement };
}

function seriesData(chart: ReturnType<typeof renderChart>["chart"]) {
  return (chart.getOption().series as { data: unknown[] }[]).map((series) => series.data);
}

it("shows the governed percentage on a pie slice with its original numeric weight", () => {
  const { chart, chartElement } = renderChart({
    chart_type: "pie", columns: ["region", "ratio"],
    rows: [{ region: 1, ratio: 0.452 }, { region: "1", ratio: 0.548 }],
    table_display_rows: [{ ratio: "45.20%" }, { ratio: "54.80%" }],
  });

  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 0 });

  expect(chartElement).toHaveTextContent("45.20%");
  const slices = seriesData(chart)[0] as { name: string; value: [number, string] }[];
  expect(slices.map(({ name, value }) => [name, value[0]])).toEqual([["1", 0.452], ['"1"', 0.548]]);
});

it("shows both governed units for equal numeric values after zooming a multi-series chart", () => {
  const rows = Array.from({ length: 15 }, (_, index) => ({
    period: `Period ${index}`, ratio: index === 13 ? 0.452 : 0.1, unit_cost: 0.452,
  }));
  const { chart, chartElement } = renderChart({
    chart_type: "multi_line_wide", columns: ["period", "ratio", "unit_cost"],
    rows,
    table_display_rows: rows.map((row) => ({
      ratio: row.ratio === 0.452 ? "45.20%" : "10.00%", unit_cost: "€0.45",
    })),
  });

  chart.dispatchAction({ type: "dataZoom", dataZoomIndex: 0, startValue: 11, endValue: 14 });
  const excludedPoint = chart.convertToPixel({ seriesIndex: 0 }, ["Period 0", 0.1]) as number[];
  expect(chart.containPixel({ gridIndex: 0 }, excludedPoint)).toBe(false);
  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 13 });

  expect(chartElement).toHaveTextContent("45.20%");
  expect(chartElement).toHaveTextContent("€0.45");
  expect(seriesData(chart).map((data) => (data[13] as unknown[])[1])).toEqual([0.452, 0.452]);
});

it("preserves typed chart members across distinct axis and series pairs", () => {
  const { chart, chartElement } = renderChart({
    chart_type: "multi_line", columns: ["period", "region", "ratio"],
    rows: [
      { period: 1, region: false, ratio: 0.1 },
      { period: "1", region: "false", ratio: 0.452 },
      { period: "1", region: false, ratio: 0.234 },
      { period: 1, region: "false", ratio: 0.11 },
    ],
    table_display_rows: [{ ratio: "10.00%" }, { ratio: "45.20%" }, { ratio: "23.40%" }, { ratio: "11.00%" }],
  });

  const option = chart.getOption() as { xAxis: { data: string[] }[]; series: { name: string }[] };
  expect(option.xAxis[0].data).toEqual(["1", '"1"']);
  expect(option.series.map(({ name }) => name)).toEqual(["false", '"false"']);
  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 1 });

  expect(chartElement).toHaveTextContent("45.20%");
  expect(chartElement).toHaveTextContent("23.40%");
  expect(chartElement).not.toHaveTextContent("10.00%");
  expect(seriesData(chart).map((data) => data.map((point) => (point as unknown[])[1])))
    .toEqual([[0.1, 0.234], [0.11, 0.452]]);
  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 0 });
  expect(chartElement).toHaveTextContent("10.00%");
  expect(chartElement).toHaveTextContent("11.00%");
});

it("falls back to the governed result table when distinct rows share an axis and series without disambiguating dimensions", () => {
  render(<VisualArtifactBlock artifact={{
    kind: "tessallite.visual.v1",
    renderer: "echarts",
    chart_type: "multi_line",
    include_table: false,
    columns: ["period", "region", "ratio"],
    rows: [
      { period: 1, region: false, ratio: 0.1 },
      { period: 1, region: false, ratio: 0.11 },
    ],
    table_display_rows: [{ ratio: "10.00%" }, { ratio: "11.00%" }],
  }} />);

  expect(screen.queryByRole("img")).toBeNull();
  expect(screen.getByText("chart.ambiguousProjection")).toBeInTheDocument();
  expect(screen.getByText("10.00%")).toBeInTheDocument();
  expect(screen.getByText("11.00%")).toBeInTheDocument();
});

it("preserves full returned member identity when extra governed dimension roles disambiguate colliding axis-series rows", () => {
  render(<VisualArtifactBlock
    artifact={{
      kind: "tessallite.visual.v1",
      renderer: "echarts",
      chart_type: "stacked_bar",
      binding: { x: "period", series: "region", y: "amount" },
      columns: ["period", "region", "amount"],
      rows: [
        { period: "Jan", region: "North", amount: 100 },
        { period: "Jan", region: "North", amount: 250 },
      ],
      table_columns: ["period", "region", "channel", "amount"],
      table_rows: [
        { period: "Jan", region: "North", channel: "Online", amount: 100 },
        { period: "Jan", region: "North", channel: "Retail", amount: 250 },
      ],
    }}
    resultMeta={{
      version: 1,
      result_id: null,
      completeness: "complete",
      overflow: false,
      reasons: [],
      rows_returned: 2,
      effective_row_limit: null,
      limit_source: "system_default",
      user_requested_limit: null,
      total_rows: 2,
      total_rows_lower_bound: null,
      column_roles: {
        period: "dimension",
        region: "dimension",
        channel: "dimension",
        amount: "measure",
      },
    }}
  />);

  const chartElement = screen.getByRole("img");
  const chart = getInstanceByDom(chartElement)!;
  const option = chart.getOption() as { xAxis: { data: string[] }[]; series: { name: string; data: unknown[] }[] };
  expect(option.xAxis[0].data).toEqual(["Jan"]);
  expect(option.series.map(({ name }) => name)).toEqual(["North - Online", "North - Retail"]);
  expect(seriesData(chart)).toEqual([[100], [250]]);
});

it("uses the correct row after reversing a horizontal chart and keeps the raw fallback", () => {
  const { chart, chartElement } = renderChart({
    chart_type: "h_bar", columns: ["valueOf", "constructor"],
    rows: [{ valueOf: false, constructor: 0.452 }, { constructor: 0.548 }],
    table_display_rows: [{}, { constructor: "54.80%" }],
  });
  const option = chart.getOption() as { yAxis: { data: string[] }[] };
  expect(option.yAxis[0].data).toEqual(["—", "false"]);

  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 0 });
  expect(chartElement).toHaveTextContent("54.80%");

  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 1 });
  expect(chartElement).toHaveTextContent("0.452");
  expect(chartElement).not.toHaveTextContent("54.80%");
});

it("falls back to the returned rows when a pie has no measurement for a member", () => {
  render(<VisualArtifactBlock artifact={{
    kind: "tessallite.visual.v1", renderer: "echarts", chart_type: "pie", include_table: false,
    columns: ["region", "amount"],
    rows: [{ region: "North", amount: 12 }, { region: "South", amount: null }],
  }} />);

  expect(screen.queryByRole("img")).toBeNull();
  expect(screen.getByRole("row", { name: "South —" })).toBeInTheDocument();
});

it("keeps NULL, empty and literal members separate on both long-series axes", () => {
  const { chart, chartElement } = renderChart({
    chart_type: "multi_line", columns: ["period", "region", "amount"],
    rows: [
      { period: null, region: "", amount: "9007199254740993" },
      { period: "", region: null, amount: "9007199254740992" },
      { period: "(blank)", region: "(blank)", amount: "9007199254740991" },
    ],
    decimal_columns: ["amount"],
  });
  const option = chart.getOption() as { xAxis: { data: string[] }[]; series: { name: string }[] };

  expect(option.xAxis[0].data).toEqual(["NULL", '""', "(blank)"]);
  expect(option.series.map(({ name }) => name)).toEqual(['""', "NULL", "(blank)"]);
  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 0 });
  expect(chartElement).toHaveTextContent("9007199254740993");
  expect(chartElement).not.toHaveTextContent("9007199254740992");
});

it("shows governed KPI card values and leaves unavailable measures unmeasured", () => {
  render(<VisualArtifactBlock artifact={{
    kind: "tessallite.visual.v1", renderer: "echarts", chart_type: "kpi",
    columns: ["ratio", "cost", "fraction", "constructor", "toString", "valueOf", "hasOwnProperty"],
    rows: [{ ratio: 0.452, cost: "9007199254740993", fraction: "0.00001", constructor: false, toString: true, hasOwnProperty: null }],
    table_display_rows: [{ ratio: "45.20%", cost: "€9,007,199,254,740,993.00", valueOf: "unused" }],
    binding: { labels: "toString" },
  }} />);

  for (const text of ["45.20%", "€9,007,199,254,740,993.00", "0.00001", "false", "ToString: true"]) {
    expect(screen.getByText(text)).toBeInTheDocument();
  }
  expect(screen.getAllByText("—")).toHaveLength(2);
});

it("retains governed formatting and raw values under reserved aliases in automatic charts", () => {
  const first = { valueOf: false, constructor: 0.452 };
  const { rerender } = render(<ChartBlock renderer="svg"
    rows={[first, { constructor: 0.548 }]}
    numericMetadata={{ column_roles: { valueOf: "dimension", constructor: "measure" } }}
    displayRows={[{ constructor: "45.20%" }, {}]}
  />);
  const chartElement = screen.getByRole("img");
  const chart = getInstanceByDom(chartElement)!;
  chart.setOption({ animation: false });
  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 0 });
  expect(chartElement).toHaveTextContent("45.20%");
  chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: 1 });
  expect(chartElement).toHaveTextContent("0.548");
  expect(chartElement).toHaveTextContent("—");

  // Single values are shown in the answer table, without an automatic chart.
  rerender(<DataTableBlock
    rows={[{ constructor: 0.452 }]}
    numericMetadata={{ column_roles: { constructor: "measure" } }}
    displayRows={[{}]}
  />);
  expect(screen.getByText("0.452")).toBeInTheDocument();
});

it("groups exact numeric and textual members by their server keys after JSON conversion", () => {
  const exact = "9007199254740993";
  const numeric = { key: "integer-member", label: exact };
  const text = { key: "text-member", label: `"${exact}"` };
  const { chart, chartElement } = renderChart({
    chart_type: "multi_line", columns: ["period", "region", "amount"],
    rows: [
      { period: exact, region: exact, amount: 70 },
      { period: exact, region: exact, amount: 40 },
      { period: exact, region: exact, amount: 90 },
    ],
    chart_members: { period: [text, numeric, numeric], region: [text, text, numeric] },
    table_display_rows: [{ amount: "€70.00" }, { amount: "€40.00" }, { amount: "€90.00" }],
  });

  const option = chart.getOption() as { xAxis: { data: string[] }[]; series: { name: string }[] };
  expect(option.xAxis[0].data).toEqual([text.label, numeric.label]);
  expect(option.series.map(({ name }) => name)).toEqual([text.label, numeric.label]);
  chart.dispatchAction({ type: "showTip", seriesIndex: 1, dataIndex: 1 });
  expect(chartElement).toHaveTextContent("€90.00");
  expect(chartElement).toHaveTextContent("€40.00");
  expect(chartElement).not.toHaveTextContent("€70.00");
});
