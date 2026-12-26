import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { valueAxisRange } from "@tessallite/shared-ui/utils/axisBounds";

const { dispose, setOption, t } = vi.hoisted(() => ({
  dispose: vi.fn(), setOption: vi.fn(), t: (key: string) => key,
}));
vi.mock("echarts/core", () => ({
  use: vi.fn(), registerTheme: vi.fn(), init: () => ({ setOption, resize: vi.fn(), dispose, on: vi.fn(), off: vi.fn() }),
}));
vi.mock("@tessallite/shared-ui/providers/ChatProvider", () => ({ useChatContext: () => ({ t }) }));
import { VisualArtifactBlock } from "@tessallite/shared-ui/components/VisualArtifactBlock";

describe("Bug-12546 chart secondary-axis scaling", () => {
  it("sets independent data-derived bounds for widely different series magnitudes", () => {
    render(<VisualArtifactBlock artifact={{ kind: "tessallite.visual.v1", renderer: "echarts",
      chart_type: "line", columns: ["period", "revenue", "ratio"], include_table: false,
      rows: [{ period: "Jan", revenue: 1000000, ratio: 0.21 },
        { period: "Feb", revenue: 1100000, ratio: 0.23 }] }} />);
    const options = setOption.mock.calls.at(-1)?.[0];
    expect(options.yAxis).toHaveLength(2);
    expect(options.yAxis[0]).toMatchObject(valueAxisRange([1000000, 1100000]));
    expect(options.yAxis[1]).toMatchObject(valueAxisRange([0.21, 0.23]));
    expect(options.yAxis[1].min).toBe(0);
    expect(options.yAxis[1].max).toBeLessThan(1);
    expect(options.series.map((s: { yAxisIndex: number }) => s.yAxisIndex)).toEqual([0, 1]);
  });
});

it("falls back to the complete governed table when chart rendering fails", () => {
  dispose.mockClear();
  setOption.mockImplementationOnce(() => { throw new Error("Cannot render chart"); });
  const tableRow = { period: "Jan", ratio: 0.0042, amount: 1234.565, fraction: 0.00001 };
  render(<VisualArtifactBlock artifact={{
    kind: "tessallite.visual.v1", renderer: "echarts", chart_type: "line",
    columns: ["period", "ratio"], rows: [{ period: "Jan", ratio: 0.0042 }],
    include_table: false,
    table_rows: [tableRow],
    table_display_rows: [{ period: "Jan", ratio: "0.42%", amount: "1,234.57 €", fraction: "0.00001" }],
  }} />);

  expect(screen.getByRole("cell", { name: "0.42%" })).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "1,234.57 €" })).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "0.00001" })).toBeInTheDocument();
  expect(dispose).toHaveBeenCalledOnce();
});
