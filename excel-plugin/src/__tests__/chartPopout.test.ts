/**
 * Chart pop-out: the two things that fail silently if they regress — offering
 * the control on a host that cannot deliver the payload, and sending the chart
 * before the dialog is listening (which loses it).
 */
import { Blob as NodeBlob } from "node:buffer";
import { describe, it, expect, vi, afterEach } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";
import { getInstanceByDom } from "echarts/core";
import ReactDOM from "react-dom/client";
import {
  buildPopoutPayload,
  isChartPopoutSupported,
  openChartPopout,
  POPOUT_READY,
  type ChartPopoutPayload,
} from "../utils/chartPopout";
import { toTurnResponse } from "@tessallite/shared-ui/utils/chatWire";
import type { ResultMeta } from "@tessallite/shared-ui";
import { toCsv, toTsv } from "../utils/popoutExport";
import { buildXlsx } from "../utils/xlsxWriter";

type Handler = (arg: unknown) => void;

const completeResult: ResultMeta = {
  version: 1,
  result_id: "result",
  completeness: "complete",
  overflow: false,
  reasons: [],
  rows_returned: 1,
  effective_row_limit: 100,
  limit_source: "system_default",
  user_requested_limit: null,
  total_rows: 1,
  total_rows_lower_bound: 1,
};

function stubOffice({
  dialogApi12 = true,
  hasDisplayDialog = true,
}: { dialogApi12?: boolean; hasDisplayDialog?: boolean } = {}) {
  const messageChild = vi.fn();
  const handlers: Record<string, Handler> = {};
  const displayDialogAsync = vi.fn(
    (_url: string, _opts: unknown, cb: (r: unknown) => void) => {
      cb({
        status: "succeeded",
        value: {
          messageChild,
          close: vi.fn(),
          addEventHandler: (event: string, handler: Handler) => {
            handlers[event] = handler;
          },
        },
      });
    },
  );

  (globalThis as Record<string, unknown>).Office = {
    AsyncResultStatus: { Succeeded: "succeeded" },
    EventType: {
      DialogMessageReceived: "dialogMessageReceived",
      DialogEventReceived: "dialogEventReceived",
    },
    context: {
      contentLanguage: "en-US",
      ui: hasDisplayDialog ? { displayDialogAsync } : {},
      requirements: { isSetSupported: () => dialogApi12 },
    },
  };
  return { messageChild, handlers, displayDialogAsync };
}

afterEach(() => {
  delete (globalThis as Record<string, unknown>).Office;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("isChartPopoutSupported", () => {
  it("is false with no Office host at all", () => {
    delete (globalThis as Record<string, unknown>).Office;
    expect(isChartPopoutSupported()).toBe(false);
  });

  it("is false when the host cannot message the dialog (DialogApi < 1.2)", () => {
    // Without messageChild the dialog would open and stay empty, so the
    // control must not be offered at all.
    stubOffice({ dialogApi12: false });
    expect(isChartPopoutSupported()).toBe(false);
  });

  it("is false when displayDialogAsync is missing", () => {
    stubOffice({ hasDisplayDialog: false });
    expect(isChartPopoutSupported()).toBe(false);
  });

  it("is true on a host with dialogs and DialogApi 1.2", () => {
    stubOffice();
    expect(isChartPopoutSupported()).toBe(true);
  });
});

describe("openChartPopout", () => {
  it("does not send the chart until the dialog says it is listening", () => {
    const { messageChild, handlers } = stubOffice();
    openChartPopout({ kind: "chart", rows: [{ a: 1 }], title: "Revenue" });

    expect(messageChild).not.toHaveBeenCalled();

    handlers.dialogMessageReceived({ message: POPOUT_READY });
    expect(messageChild).toHaveBeenCalledTimes(1);
    expect(JSON.parse(messageChild.mock.calls[0][0] as string)).toEqual({
      kind: "chart",
      rows: [{ a: 1 }],
      title: "Revenue",
    });
  });

  it("ignores dialog messages that are not the ready signal", () => {
    const { messageChild, handlers } = stubOffice();
    openChartPopout({ kind: "chart", rows: [{ a: 1 }] });

    handlers.dialogMessageReceived({ message: "something-else" });
    expect(messageChild).not.toHaveBeenCalled();
  });

  it("exports computed and outer aggregate decimals using the returned column metadata", () => {
    const { messageChild, handlers } = stubOffice();
    const turn = toTurnResponse({
      id: "answer",
      user_message: "Show the result as a table",
      answer_text: null,
      query_result_sample: [
        { code: "0042", net_delta: "+20.50", avg_total: "-12.5", amount: "-42" },
      ],
      citations: [{ kind: "measure", name: "amount", display_name: "Amount", id: "measure", value: null }],
      result_meta: {
        ...completeResult,
        decimal_columns: ["net_delta", "avg_total"],
      },
    });
    openChartPopout(buildPopoutPayload(turn)!);
    handlers.dialogMessageReceived({ message: POPOUT_READY });

    const { columns, rows, measureColumns: decimalColumns } = JSON.parse(
      messageChild.mock.calls[0][0] as string,
    ) as ChartPopoutPayload;
    expect(toCsv(columns!, rows!, decimalColumns, undefined, "en-US")).toBe(
      '\uFEFFcode,net_delta,avg_total,amount\r\n"\t0042",20.50,-12.5,"\t-42"',
    );
    expect(toTsv(columns!, rows!, decimalColumns)).toBe(
      "code\tnet_delta\tavg_total\tamount\n'0042\t20.50\t-12.5\t'-42",
    );
  });

  it("exports complete answers and refuses to save or copy previews", async () => {
    const { messageChild, handlers } = stubOffice();
    const messageParent = vi.fn();
    let receivePayload: Handler = () => {};
    Object.assign(Office, { onReady: (callback: () => void) => callback() });
    Object.assign(Office.context.ui, {
      messageParent,
      addHandlerAsync: (_event: string, handler: Handler, ready: () => void) => {
        receivePayload = handler;
        ready();
      },
    });
    vi.stubGlobal("Excel", { createWorkbook: vi.fn() });
    vi.stubGlobal("Blob", NodeBlob);
    const createObjectURL = vi.fn((_blob: NodeBlob) => "blob:answer");
    vi.stubGlobal("URL", Object.assign(class extends URL {}, { createObjectURL, revokeObjectURL: vi.fn() }));
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("ClipboardItem", undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    vi.stubGlobal("ResizeObserver", class {
      observe() {}
      disconnect() {}
    });
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(960);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(540);
    const drawImage = vi.fn();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      measureText: (text: string) => ({ width: text.length * 7 }),
      fillRect() {},
      drawImage,
    } as unknown as CanvasRenderingContext2D);

    const tableRows = [{ code: "0012345", avg_total: "-12.5", caption: "=1+2" }];
    const turn = toTurnResponse({
      id: "saved",
      user_message: "Show the average as a table",
      answer_text: null,
      query_result_sample: tableRows,
      rendered_output: JSON.stringify({
        kind: "tessallite.visual.v1",
        renderer: "echarts",
        chart_type: "kpi",
        columns: Object.keys(tableRows[0]),
        rows: tableRows,
        include_table: true,
      }),
      citations: [{ kind: "measure", name: "amount", display_name: "Amount", id: "measure", value: null }],
      result_meta: completeResult,
    });
    openChartPopout(buildPopoutPayload(turn)!);
    handlers.dialogMessageReceived({ message: POPOUT_READY });

    const host = document.createElement("div");
    host.id = "root";
    document.body.appendChild(host);
    const createRoot = vi.spyOn(ReactDOM, "createRoot");
    try {
      await act(async () => { await import("../chart-dialog"); });
      act(() => receivePayload({ message: messageChild.mock.calls[0][0] }));
      expect(screen.getByRole("cell", { name: "-12.5" })).toBeTruthy();
      messageParent.mockClear();
      const save = screen.getByRole<HTMLButtonElement>("button", { name: "Save" });
      const copy = screen.getByRole<HTMLButtonElement>("button", { name: "Copy" });
      expect(save.disabled).toBe(true);
      expect(copy.disabled).toBe(true);
      expect(screen.getByRole("status").textContent).toContain("missing column types");
      const answer = buildPopoutPayload({
        ...turn, result_meta: { ...completeResult, column_types: { avg_total: "text" } },
        semantic_query: { model_id: "model-1", where: [{ name: "region", op: "eq", value: "West" }], order: { amount: "desc" } },
      }, undefined, {
        model: "Other", persona: "Other role", modelPersonas: { "model-1": "persona-1" },
        names: { "model-1": "Sales", "persona-1": "Retail" },
      })!;
      const derived = buildPopoutPayload({
        ...turn, semantic_query: { model_id: "Sales", replayable: false },
      }, undefined, { model: "Other", persona: "Other role", modelPersonas: { Sales: "Retail" } })!;
      expect(derived.provenance).toMatch(/Sales.*Retail.*unavailable/);
      expect(derived.provenance).not.toContain("Other");
      const unchosen = buildPopoutPayload({
        ...turn, semantic_query: { model_id: "model-1" },
        result_meta: { ...completeResult, drill_scope: {
          model_id: "model-1", deployed_version_id: "v1", persona_id: "persona-1", fact_group_id: null,
        } },
      }, undefined, { model: "model-1", persona: null, names: { "model-1": "Sales", "persona-1": "Retail" } })!;
      expect(unchosen.provenance).toContain("Viewing as: Retail");
      expect(answer.provenance).not.toMatch(/model-1|persona-1/);
      expect(answer.provenance).toMatch(/Source: Tessallite.*Sales.*Retail.*region.*West.*amount desc.*Complete.*result.*UTC/);
      act(() => receivePayload({ message: JSON.stringify(answer) }));
      expect(save.disabled).toBe(false);
      expect(copy.disabled).toBe(false);
      vi.spyOn(save, "getBoundingClientRect").mockReturnValue(new DOMRect(1, 1, 30, 30));
      await act(async () => { fireEvent.click(copy); });
      expect(writeText).toHaveBeenLastCalledWith("code\tavg_total\tcaption\n'0012345\t'-12.5\t'=1+2\n" + answer.provenance);
      for (const format of ["Excel", "CSV", "TSV"]) {
        fireEvent.click(save);
        fireEvent.click(screen.getByRole("menuitem", { name: format }));
      }
      const workbook = JSON.parse(messageParent.mock.calls[0][0]);
      expect(workbook.type).toBe("createWorkbook");
      const workbookXml = atob(workbook.base64);
      expect(workbookXml).toContain(answer.provenance);
      for (const [file] of createObjectURL.mock.calls) expect(await file.text()).toContain(answer.provenance);
      expect(workbookXml).toContain('<c r="A2" t="inlineStr"><is><t xml:space="preserve">0012345</t>');
      expect(workbookXml).toContain('<c r="B2" t="inlineStr"><is><t xml:space="preserve">-12.5</t>');
      expect(workbookXml).toContain('<c r="C2" t="inlineStr"><is><t xml:space="preserve">=1+2</t>');
      expect(createObjectURL).toHaveBeenCalledTimes(2);

      const memberValues = [
        "12.50", "12.50", null, "", "—", -1, true, "true", false, 1.0000000000000002, -2, -2, 2, 2, "'2.0", "2", "2.0",
      ];
      const canonicalRows = Array.from({ length: 51 }, (_, index) => ({
        code: index < memberValues.length ? memberValues[index] : `00${index}`,
        avg_total: `-${index + 1}.5`,
      }));
      const captions = [
        {}, { code: '"12.50"' }, { code: "NULL" }, { code: '""' }, {}, { code: "-1.0" },
        { code: "true" }, { code: '"true"' }, { code: "false" }, { code: "1.0000000000000002" },
        { code: "-2.0" }, {}, { code: "2.0" }, {},
      ];
      const memberLabels = canonicalRows.map((_, index) => captions[index] ?? {});
      const canonicalTurn = {
        ...turn,
        query_result_sample: canonicalRows.slice(0, 50),
        query_result_rows: canonicalRows.length,
        rendered_output: JSON.stringify({
          kind: "tessallite.visual.v1",
          renderer: "echarts",
          chart_type: null,
          columns: ["code", "avg_total"],
          rows: canonicalRows,
          table_columns: ["avg_total", "code"],
          table_rows: canonicalRows,
          table_member_labels: memberLabels,
          table_display_rows: canonicalRows.map(({ avg_total }) => ({ avg_total: `USD ${avg_total}` })),
        }),
        result_meta: {
          ...completeResult,
          rows_returned: canonicalRows.length,
          total_rows: canonicalRows.length,
          total_rows_lower_bound: canonicalRows.length,
          decimal_columns: ["avg_total"],
          sample_display_rows: canonicalRows.slice(0, 50).map(() => ({ avg_total: "Sample only" })),
        },
      };
      const canonical = buildPopoutPayload(canonicalTurn)!;
      act(() => receivePayload({ message: JSON.stringify(canonical) }));
      expect(screen.getByRole("cell", { name: "USD -1.5" })).toBeTruthy();
      expect(screen.getByRole("cell", { name: '"12.50"' })).toBeTruthy();
      for (const caption of ["NULL", '""', "—", "-1.0", "true", '"true"', "false", "1.0000000000000002", "-2.0", "-2"]) {
        expect(screen.getByRole("cell", { name: caption })).toBeTruthy();
      }
      expect(screen.queryByRole("cell", { name: "Sample only" })).toBeNull();
      expect(save.disabled).toBe(false);
      expect(copy.disabled).toBe(false);
      for (const format of ["Excel", "CSV", "TSV"]) {
        fireEvent.click(save);
        fireEvent.click(screen.getByRole("menuitem", { name: format }));
      }
      await act(async () => { fireEvent.click(copy); });
      const csv = createObjectURL.mock.calls[2][0];
      const tsv = createObjectURL.mock.calls[3][0];
      const csvMembers = [
        '"\t12.50"', '"\t""12.50"""', '"\tNULL"', '"\t"""""', "—", "-1", "true", '"\t""true"""',
        "false", '"\t1.0000000000000002"', '"\t-2.0"', "-2", '"\t2.0"', "2", `"\t'2.0"`, '"\t2"', '"\t2.0"',
      ];
      expect.soft(await csv.text()).toBe([
        "avg_total,code",
        ...canonicalRows.map(({ avg_total, code }, index) => `${avg_total},${csvMembers[index] ?? `"\t${code}"`}`),
        canonical.provenance,
      ].join("\r\n"));
      const tsvMembers = [
        "'12.50", `"'""12.50"""`, "'NULL", `"'"""""`, "—", "-1", "true", `"'""true"""`,
        "false", "'1.0000000000000002", "'-2.0", "-2", "'2.0", "2", "''2.0", "'2", "'2.0",
      ];
      const expectedTsv = [
        "avg_total\tcode",
        ...canonicalRows.map(({ avg_total, code }, index) => `${avg_total}\t${tsvMembers[index] ?? `'${code}`}`),
        canonical.provenance,
      ].join("\n");
      expect.soft(await tsv.text()).toBe(expectedTsv);
      expect.soft(writeText).toHaveBeenLastCalledWith(expectedTsv);
      const canonicalWorkbook = new TextDecoder().decode(Uint8Array.from(
        atob(JSON.parse(messageParent.mock.calls.at(-1)![0]).base64), byte => byte.charCodeAt(0),
      ));
      const worksheet = canonicalWorkbook.match(/<worksheet[\s\S]*?<\/worksheet>/)?.[0];
      const sheet = new DOMParser().parseFromString(worksheet ?? "", "text/xml");
      const workbookMembers = ["12.50", '"12.50"', "NULL", '""', "—", "-1", "1", '"true"', "0", undefined, "-2.0", "-2", "2.0", "2"];
      expect.soft(Array.from(sheet.querySelectorAll("row"), (row) => [
        row.querySelector("c:first-child v, c:first-child is t")?.textContent,
        row.querySelector("c:last-child is t, c:last-child v")?.textContent,
      ])).toEqual([
        ["avg_total", "code"],
        ...canonicalRows.map(({ avg_total, code }, index) => [avg_total, workbookMembers[index] ?? String(code)]),
        [canonical.provenance, canonical.provenance],
      ]);
      expect(sheet.querySelectorAll("row c:first-child v")).toHaveLength(canonicalRows.length);
      expect(Array.from(sheet.querySelectorAll("row c:last-child v"), cell => [
        cell.parentElement?.getAttribute("t"), cell.textContent,
      ])).toEqual([[null, "-1"], ["b", "1"], ["b", "0"], [null, "-2"], [null, "2"]]);

      const chartRows = [{ region: "=1+2", amount: null }];
      const chartArtifact = {
        kind: "tessallite.visual.v1",
        renderer: "echarts",
        chart_type: "bar",
        columns: ["region", "amount"],
        rows: chartRows,
        include_table: false,
      };
      const chartTurn = {
        ...turn,
        query_result_sample: chartRows,
        result_meta: { ...completeResult, result_columns: ["region", "amount"] },
        rendered_output: JSON.stringify(chartArtifact),
      };
      const chartPayload = buildPopoutPayload(chartTurn)!;
      act(() => receivePayload({ message: JSON.stringify(chartPayload) }));
      expect(screen.getByRole("cell", { name: "=1+2" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Copy table as TSV" })).toBeNull();
      await act(async () => { fireEvent.click(copy); });
      expect(writeText).toHaveBeenLastCalledWith("region\tamount\n'=1+2\t\n" + chartPayload.provenance);
      fireEvent.click(save);
      expect(screen.queryByRole("menuitem", { name: "SVG" })).toBeNull();
      fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
      expect(createObjectURL).toHaveBeenCalledTimes(5);

      const fallbackRows = [
        { ...chartRows[0], avg_total: "-12.5" },
        { region: "South", amount: null, avg_total: "-20.5" },
      ];
      const fallbackColumns = ["avg_total", "region", "amount"];
      const fallbackArtifact = {
        ...chartArtifact,
        include_table: true,
        table_columns: fallbackColumns,
        table_rows: fallbackRows,
        table_display_rows: [{ avg_total: "USD -12.5" }, { avg_total: "USD -20.5" }],
      };
      const fallbackTurn = {
        ...chartTurn,
        query_result_rows: fallbackRows.length,
        query_result_sample: [...fallbackRows].reverse(),
        result_meta: {
          ...completeResult,
          rows_returned: fallbackRows.length,
          total_rows: fallbackRows.length,
          total_rows_lower_bound: fallbackRows.length,
          decimal_columns: ["avg_total"],
          sample_display_rows: [{ avg_total: "CAD -20.5" }, { avg_total: "CAD -12.5" }],
        },
        rendered_output: JSON.stringify(fallbackArtifact),
      };
      const chartOnlyTurn = {
        ...fallbackTurn,
        query_result_sample: fallbackRows,
        semantic_query: null,
        result_meta: {
          ...fallbackTurn.result_meta, result_columns: fallbackColumns,
          sample_display_rows: [{ avg_total: "CAD -12.5" }, { avg_total: "CAD -20.5" }],
        },
        rendered_output: JSON.stringify({
          ...chartArtifact,
          rows: [...chartRows, { region: "South", amount: null }],
        }),
      };
      for (const completeTurn of [fallbackTurn, chartOnlyTurn]) {
        const complete = buildPopoutPayload(completeTurn)!;
        act(() => receivePayload({ message: JSON.stringify(complete) }));
        expect(screen.getAllByRole("columnheader").map((header) => header.textContent))
          .toEqual(["Avg Total", "Region", "Amount"]);
        const display = completeTurn === fallbackTurn ? "USD -20.5" : "CAD -20.5";
        expect(screen.getByRole("cell", { name: display })).toBeTruthy();
        expect(screen.getByRole("cell", { name: "South" })).toBeTruthy();
        expect(save.disabled).toBe(false);
        expect(copy.disabled).toBe(false);
        fireEvent.click(save);
        fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
        expect(await createObjectURL.mock.calls.at(-1)![0].text())
          .toBe('avg_total,region,amount\r\n-12.5,"\t=1+2",\r\n-20.5,South,\r\n' + complete.provenance);
        await act(async () => { fireEvent.click(copy); });
        expect(writeText).toHaveBeenLastCalledWith("avg_total\tregion\tamount\n-12.5\t'=1+2\t\n-20.5\tSouth\t\n" + complete.provenance);
      }

      messageParent.mockClear();
      createObjectURL.mockClear();
      writeText.mockClear();
      const previewCases = [
        { ...turn, result_meta: { ...completeResult, rows_returned: 2, total_rows: 2 } },
        { ...turn, result_meta: { ...completeResult, completeness: "partial" as const, overflow: true, total_rows: null } },
        { ...turn, result_meta: null, query_result_rows: 2 },
        { ...chartTurn, query_result_rows: 2, query_result_sample: [...chartRows, { region: "South", amount: null }] },
        { ...chartOnlyTurn, query_result_sample: [fallbackRows[0], { region: "South", amount: null }] },
        { ...chartOnlyTurn, query_result_sample: fallbackRows.slice(0, 1) },
        {
          ...fallbackTurn,
          rendered_output: JSON.stringify({
            ...fallbackArtifact,
            rows: [...chartRows, { region: "South", amount: null }],
            table_rows: fallbackRows.slice(0, 1),
          }),
        },
      ];
      for (const preview of previewCases) {
        act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload(preview)) }));
        expect(screen.getByRole("cell", { name: "=1+2" })).toBeTruthy();
        expect(screen.getByRole("status").textContent).toContain("partial result");
        expect(save.disabled).toBe(true);
        expect(copy.disabled).toBe(true);
        fireEvent.click(save);
        fireEvent.click(copy);
      }
      expect(messageParent).not.toHaveBeenCalled();
      expect(createObjectURL).not.toHaveBeenCalled();
      expect(writeText).not.toHaveBeenCalled();

      for (const unverified of [
        { ...chartOnlyTurn, query_result_sample: null },
        { ...chartOnlyTurn, result_meta: fallbackTurn.result_meta },
      ]) {
        act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload(unverified)) }));
        expect(screen.getByRole("cell", { name: "=1+2" })).toBeTruthy();
        expect(screen.getByRole("status").textContent).toContain("could not be verified");
        expect(save.disabled).toBe(true);
        expect(copy.disabled).toBe(true);
      }

      const exactAmount = "123456789012345678.1250";
      const numericChartRows = [
        { region: "North", amount: exactAmount, code: "$1,200" },
        { region: "South", amount: "20.000", code: "12%" },
      ];
      const numericArtifact = JSON.stringify({
        kind: "tessallite.visual.v1",
        renderer: "echarts",
        chart_type: "bar",
        columns: ["region", "amount", "code"],
        rows: numericChartRows,
        palette: "high_contrast",
      });
      const autoChartTurn = {
        ...turn,
        result_meta: {
          ...completeResult, rows_returned: 2, total_rows: 2, total_rows_lower_bound: 2,
          decimal_columns: ["amount"],
          column_roles: { region: "dimension", amount: "measure", code: "dimension" } as const,
          chart_color_palette: "colorblind_safe",
        },
        query_result_sample: numericChartRows,
        rendered_output: null,
      };
      for (const rendered_output of [numericArtifact, null]) {
        act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload({
          ...autoChartTurn, rendered_output, query_result_rows: 3,
        })) }));
        const chart = getInstanceByDom(screen.getByRole("img"))!;
        expect(chart.getOption().color).toContain(rendered_output ? "#0047AB" : "#0072B2");
        const series = chart.getOption().series as Array<{
          data: Array<number | { value: number }>;
          tooltip: { valueFormatter: (value: number, dataIndex: number) => string };
        }>;
        expect(series).toHaveLength(1);
        const datum = series[0].data[0];
        const plotted = typeof datum === "number" ? datum : datum.value;
        expect(plotted).toBe(Number(exactAmount));
        expect(series[0].tooltip.valueFormatter(plotted, 0)).toBe(exactAmount);
        expect(chart.getOption().toolbox ?? []).toHaveLength(0);
        expect(screen.getByRole("status").textContent).toContain("partial result");
        expect(save.disabled).toBe(true);
        expect(copy.disabled).toBe(true);
        fireEvent.click(save);
        fireEvent.click(copy);
        expect(screen.queryByRole("menu")).toBeNull();
      }
      expect(createObjectURL).not.toHaveBeenCalled();
      expect(writeText).not.toHaveBeenCalled();

      const exactMember = "9007199254740993";
      act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload({
        ...autoChartTurn,
        result_meta: {
          ...autoChartTurn.result_meta,
          column_roles: { region: "dimension", amount: "measure" },
          sample_members: [
            { key: "null", label: "NULL" }, { key: "empty", label: '""' },
            { key: "integer", label: exactMember }, { key: "text", label: `"${exactMember}"` },
          ],
        },
        query_result_sample: [
          { region: null, amount: 11 }, { region: "", amount: 12 },
          { region: exactMember, amount: 13 }, { region: exactMember, amount: 14 },
        ],
      })) }));
      const memberChart = getInstanceByDom(screen.getByRole("img"))!;
      expect(memberChart.getOption().series).toMatchObject([{ type: "pie", data: [
        { name: "NULL", value: 11 }, { name: '""', value: 12 },
        { name: exactMember, value: 13 }, { name: `"${exactMember}"`, value: 14 },
      ] }]);

      act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload(autoChartTurn)) }));
      fireEvent.click(save);
      await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: "SVG" })); });
      const chartFile = createObjectURL.mock.calls[0][0];
      expect(chartFile.type).toBe("image/svg+xml;charset=utf-8");
      expect(await chartFile.text()).toContain("Source: Tessallite");
      expect(await chartFile.text()).not.toContain("Partial chart");

      vi.stubGlobal("Image", class {
        onload?: () => void;
        naturalWidth = 960;
        naturalHeight = 568;
        set src(_url: string) { this.onload?.(); }
      });
      vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((resolve) => {
        resolve(new Blob(["png"], { type: "image/png" }));
      });
      vi.stubGlobal("ClipboardItem", class {
        constructor(readonly formats: Record<string, Blob>) {}
      });
      const write = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal("navigator", { clipboard: { write } });
      await act(async () => { fireEvent.click(copy); });
      expect(drawImage).toHaveBeenCalledTimes(1);
      expect(write).toHaveBeenCalledTimes(1);
      expect(Object.keys(write.mock.calls[0][0][0].formats)).toEqual(["image/png"]);

      const showAutoChart = (
        rows: Record<string, unknown>[],
        roles: NonNullable<ResultMeta["column_roles"]>,
        types?: ResultMeta["column_types"],
      ) => {
        act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload({
          ...autoChartTurn,
          query_result_sample: rows,
          query_result_rows: rows.length,
          result_meta: {
            ...completeResult,
            rows_returned: rows.length, total_rows: rows.length, total_rows_lower_bound: rows.length,
            column_roles: roles, column_types: types,
          },
        })) }));
        return getInstanceByDom(screen.getByRole("img"))!;
      };
      const roles = { region: "dimension", amount: "measure" } as const;
      const manyMembers = Array.from({ length: 81 }, (_, index) => ({
        region: `Member ${index + 1}`, amount: index + 1,
      }));
      const limitedMembers = showAutoChart(manyMembers, roles);
      const visibleMembers = manyMembers.slice(0, 80);
      expect(limitedMembers.getOption().xAxis).toMatchObject([{ data: visibleMembers.map(row => row.region) }]);
      expect(limitedMembers.getOption().series).toMatchObject([{ data: visibleMembers.map(row => row.amount) }]);
      const expectPartialSvg = async () => {
        expect(save.disabled).toBe(false);
        fireEvent.click(save);
        await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: "SVG" })); });
        const image = await createObjectURL.mock.calls.at(-1)![0].text();
        const document = new DOMParser().parseFromString(image, "image/svg+xml");
        expect(document.documentElement.firstElementChild?.localName).toBe("rect");
        expect(document.documentElement.querySelector(":scope > text")?.textContent).toBe("Partial chart");
      };
      await expectPartialSvg();

      const limitedMeasures = showAutoChart(
        ["North", "South"].map(region => ({
          region, amount: 1, cost: 2, profit: 3, tax: 4, bonus: 5,
        })),
        { ...roles, cost: "measure", profit: "measure", tax: "measure", bonus: "measure" },
      );
      expect(limitedMeasures.getOption().series).toMatchObject(
        ["Amount", "Cost", "Profit", "Tax"].map(name => ({ name })),
      );
      await expectPartialSvg();
      await act(async () => { fireEvent.click(copy); });
      expect(await createObjectURL.mock.calls.at(-1)![0].text()).toContain(">Partial chart</text>");
      fireEvent.click(save);
      await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: "PNG" })); });
      expect(await createObjectURL.mock.calls.at(-2)![0].text()).toContain(">Partial chart</text>");

      const zoomed = showAutoChart(manyMembers.slice(0, 10), roles);
      act(() => zoomed.dispatchAction({ type: "dataZoom", start: 20, end: 100 }));
      await expectPartialSvg();
      const hidden = showAutoChart(manyMembers.slice(0, 2), roles);
      act(() => hidden.dispatchAction({ type: "legendUnSelect", name: "Member 1" }));
      await expectPartialSvg();

      const binary = showAutoChart(
        [{ region: "0x00000001", amount: 8 }, { region: "0x00000002", amount: 5 }],
        roles, { region: "bytea" },
      );
      expect(binary.getOption().series).toMatchObject([{ type: "pie", data: [
        { name: "0x00000001", value: 8 }, { name: "0x00000002", value: 5 },
      ] }]);
      const trend = showAutoChart(
        [{ region: "2026-01-01T00:00:00", amount: 8 }, { region: "2026-02-01T00:00:00", amount: 5 }],
        roles, { region: "timestamp" },
      );
      expect(trend.getOption().series).toMatchObject([{ type: "line", data: [8, 5] }]);
      expect(trend.getOption().xAxis).toMatchObject([{ data: ["2026-01-01T00:00:00", "2026-02-01T00:00:00"] }]);
      const extracted = showAutoChart(
        [{ month: 1, amount: 8 }, { month: 2, amount: 5 }],
        { month: "dimension", amount: "measure" }, { month: "numeric" },
      );
      expect(extracted.getOption().series).toMatchObject([{ type: "pie", data: [
        { name: "1", value: 8 }, { name: "2", value: 5 },
      ] }]);

      act(() => receivePayload({ message: JSON.stringify(buildPopoutPayload({
        ...autoChartTurn,
        result_meta: {
          ...autoChartTurn.result_meta,
          column_roles: { region: "dimension", amount: "measure" },
        },
      })) }));
      expect(screen.queryByRole("img")).toBeNull();
      expect(screen.getByText(/Automatic chart unavailable/)).toBeTruthy();
      expect(screen.getByRole("cell", { name: exactAmount })).toBeTruthy();
      expect(save.disabled).toBe(false);

      act(() => receivePayload({
        message: JSON.stringify(buildPopoutPayload({ ...turn, result_meta: null })),
      }));
      expect(screen.getByRole("status").textContent).toContain("could not be verified");
      expect(save.disabled).toBe(true);
      expect(copy.disabled).toBe(true);

      const emptyChart = { ...chartPayload, rows: [], artifact: { ...chartPayload.artifact, rows: [] } };
      act(() => receivePayload({ message: JSON.stringify(emptyChart) }));
      expect(screen.getByText("This answer has nothing to show.")).toBeTruthy();
      expect(save.disabled).toBe(true);
      expect(copy.disabled).toBe(true);
    } finally {
      act(() => createRoot.mock.results[0]?.value?.unmount());
      host.remove();
    }
  });

  it("saves ordinary decimals as numbers and preserves out-of-range decimals as workbook text", () => {
    const rows: Record<string, unknown>[] = [
      { code: "0042", amount: "+20.50", constructor: "West" },
      { code: "-42", amount: "-12.5" },
      { code: null, amount: "-9007199254740993.1250" },
      { code: null, amount: "-1e-400" },
      { code: null, amount: "1234567890123456" },
      { code: null, amount: "-1e308" },
    ];
    // The XLSX writer stores its ZIP members uncompressed.
    const stored = new TextDecoder().decode(buildXlsx(["code", "amount", "constructor"], rows, { decimalColumns: ["amount"] }));
    const sheet = stored.match(/<worksheet[\s\S]*?<\/worksheet>/)?.[0];
    const xml = new DOMParser().parseFromString(sheet ?? "", "text/xml");
    const cell = (ref: string) => xml.querySelector(`c[r="${ref}"]`);

    const numericCells = ["B2", "B3"].map((ref) => Number(cell(ref)?.querySelector("v")?.textContent));
    expect(numericCells).toEqual([20.5, -12.5]);
    expect(numericCells.reduce((sum, n) => sum + n)).toBe(8);
    expect(cell("C3")).toBeNull();
    for (const [ref, original] of [
      ["A2", "0042"], ["A3", "-42"], ["B4", "-9007199254740993.1250"],
      ["B5", "-1e-400"], ["B6", "1234567890123456"], ["B7", "-1e308"], ["C2", "West"],
    ]) {
      expect(cell(ref)?.getAttribute("t")).toBe("inlineStr");
      expect(cell(ref)?.querySelector("is t")?.textContent).toBe(original);
    }
  });

  it("opens a same-origin dialog URL", () => {
    const { displayDialogAsync } = stubOffice();
    openChartPopout({ kind: "chart", rows: [] });
    const url = displayDialogAsync.mock.calls[0][0] as string;
    expect(url).toBe(new URL("chart-dialog.html", document.baseURI).href);
  });
});
