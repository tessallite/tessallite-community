import "@testing-library/jest-dom/vitest";
import { act, screen } from "@testing-library/react";
import type { ResultMeta } from "@tessallite/shared-ui";
import { getInstanceByDom } from "echarts/core";
import ReactDOM from "react-dom/client";
import { expect, it, vi } from "vitest";
import { buildPopoutPayload } from "../utils/chartPopout";

const completeResult: ResultMeta = {
  version: 1, result_id: "result", completeness: "complete", overflow: false,
  reasons: [], rows_returned: 1, effective_row_limit: 100, limit_source: "system_default",
  user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
};

it("shows governed percentages and exact unformatted values in Excel pop-outs", async () => {
  let receivePayload!: (arg: { message: string }) => void;
  vi.stubGlobal("Office", {
    onReady: (callback: () => void) => callback(),
    EventType: { DialogParentMessageReceived: "parentMessage" },
    context: {
      ui: {
        addHandlerAsync: (_event: string, handler: typeof receivePayload, ready: () => void) => {
          receivePayload = handler;
          ready();
        },
        messageParent: vi.fn(),
      },
    },
  });
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(640);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(360);
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    measureText: (text: string) => ({ width: text.length * 8 }),
  } as CanvasRenderingContext2D);
  const host = document.createElement("div");
  host.id = "root";
  document.body.appendChild(host);
  const createRoot = vi.spyOn(ReactDOM, "createRoot");

  try {
    await act(async () => { await import("../chart-dialog"); });
    const rows = [
      { account: "00123456789012345678", ratio: "0.452" },
      { account: "00123456789012345679", ratio: "0" },
    ];
    const turn = { rendered_output: null, query_result_rows: rows.length, user_message: "Show the ratio" };
    const payload = buildPopoutPayload({
      ...turn, query_result_sample: rows,
      result_meta: {
        ...completeResult, rows_returned: rows.length,
        table: null,
        column_types: { account: "text" },
        column_roles: { account: "dimension", ratio: "measure" },
        decimal_columns: ["ratio"],
        sample_display_rows: [{ ratio: "45.20%" }, { ratio: "0.00%" }],
      },
    });
    act(() => receivePayload({ message: JSON.stringify(payload) }));
    const element = screen.getByRole("img");
    const chart = getInstanceByDom(element)!;
    chart.setOption({ animation: false });
    chart.dispatchAction({ type: "showTip", seriesIndex: 0, name: rows[0].account });

    expect(element.textContent).toMatch(/00123456789012345678\s*45\.20%/);
    const [series] = chart.getOption().series as { data: { name: string; value: [number, string] }[] }[];
    expect(series.data.map((point) => [point.name, point.value[0]])).toEqual([
      [rows[0].account, 0.452], [rows[1].account, 0],
    ]);

    const fallbackPayload = buildPopoutPayload({
      ...turn, query_result_sample: rows,
      result_meta: {
        ...completeResult, rows_returned: rows.length,
        column_roles: { ratio: "measure" },
        table: {
          table_rows: rows.map(({ ratio }) => ({ ratio })),
          table_display_rows: [{ ratio: "45.20%" }, { ratio: "0.00%" }],
        },
      },
    });
    act(() => receivePayload({ message: JSON.stringify(fallbackPayload) }));
    expect(screen.getByText(/Automatic chart unavailable/)).toBeVisible();
    expect(screen.getByRole("cell", { name: "45.20%" })).toBeVisible();
    expect(screen.queryByRole("img")).toBeNull();

    const kpiPayload = buildPopoutPayload({
      ...turn, query_result_rows: 1, rendered_output: "<div><span>45.20%</span></div>",
      query_result_sample: [{ ratio: 0.452 }],
      result_meta: { ...completeResult, table: null, sample_display_rows: [{ ratio: "45.20%" }] },
    });
    act(() => receivePayload({ message: JSON.stringify(kpiPayload) }));
    expect(screen.getByRole("cell", { name: "45.20%" })).toBeTruthy();

    for (const number_formats_unavailable of [true, undefined]) {
      const unformattedPayload = buildPopoutPayload({
        ...turn, query_result_rows: 1,
        query_result_sample: [{ ratio: 0.875 }],
        result_meta: {
          ...completeResult, number_formats_unavailable, sample_display_rows: [{ ratio: "0.875" }],
        },
      });
      act(() => receivePayload({ message: JSON.stringify(unformattedPayload) }));
      expect(screen.getByRole("cell", { name: "0.875" })).toBeTruthy();
      expect(screen.queryByRole("alert") !== null).toBe(number_formats_unavailable === true);
    }

    const booleanPayload = buildPopoutPayload({
      ...turn, rendered_output: "<div>Account statuses</div>",
      query_result_sample: [{ active: true }, { active: false }],
      result_meta: {
        ...completeResult,
        rows_returned: 2,
        table: null,
        sample_display_rows: [{ active: "True" }, { active: "False" }],
      },
    });
    act(() => receivePayload({ message: JSON.stringify(booleanPayload) }));
    expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Yes", "No"]);
  } finally {
    act(() => createRoot.mock.results[0]?.value?.unmount());
    host.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("keeps the original capped chart sample when the saved table has its own row ordering", () => {
  const returnedRows = Array.from({ length: 51 }, (_, index) => ({
    region: `Region ${index + 1}`, ratio: (index + 1) / 100,
  }));
  const rows = returnedRows.slice(0, 50);
  const tableRows = [...returnedRows].reverse();
  const result_meta = {
    ...completeResult,
    rows_returned: returnedRows.length,
    column_roles: { region: "dimension", ratio: "measure" } as const,
    table: {
      table_columns: ["region", "ratio"],
      table_rows: tableRows,
      table_display_rows: tableRows.map(({ ratio }) => ({ ratio: `${(ratio * 100).toFixed(2)}%` })),
    },
  };
  const turn = {
    rendered_output: null, query_result_sample: rows, query_result_rows: returnedRows.length,
    user_message: "Show the ratios", result_meta,
  };
  const legacyPayload = buildPopoutPayload(turn)!;
  expect(legacyPayload.rows).toEqual(rows);
  expect(legacyPayload.chartDisplayRows).toBeUndefined();

  const sample_display_rows = [...result_meta.table.table_display_rows].reverse().slice(0, rows.length);
  const payload = buildPopoutPayload({
    ...turn, result_meta: { ...result_meta, sample_display_rows },
  }, tableRows.slice(0, rows.length))!;
  expect(payload.rows).toEqual(rows);
  expect(payload.chartDisplayRows).toEqual(sample_display_rows);
  expect(payload.completeness).toBe("partial");
});
