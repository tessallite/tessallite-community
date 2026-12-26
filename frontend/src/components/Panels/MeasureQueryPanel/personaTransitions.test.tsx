import * as defaults from "../../../api/systemDefaults";
import browserDefaults from "../../../api/browserDefaults.fixture.json";
/** Mounted pivot/export transitions. API I/O is isolated, not the state owner. */
import { act, configure, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import ExcelJS from "exceljs";
import type { Dimension, DrillThroughResponse, ExecuteResponse, Measure, Model } from "../../../api/types";
import { I18nContext } from "../../../i18n";
import en from "../../../i18n";
import { useBuilderStore, workingModelKey } from "../../../store/builderStore";
import type { Slicer } from "./types";

// Every mount resolves a chain of scope, catalogue and compatibility requests
// before Run enables. Under parallel suite load that chain can exceed the
// default one-second wait; no test here waits for something to stay absent.
configure({ asyncUtilTimeout: 10_000 });

const filterContext = vi.hoisted(() => ({
  compatibility: vi.fn(),
  pickerListPending: false,
  chosenPending: false,
  changeSlicers: null as null | ((slicers: Slicer[]) => void),
}));

const model = { id: "model", slug: "owned", display_name: "Owned", deployed_version_id: "v1" } as Model;
const measures = [{ id: "amount", name: "amount", display_name: "Amount",
  default_agg: "sum", data_type: "numeric", measure_type: "standard", is_additive: true }] as Measure[];
const dimensions = [
  { id: "region", name: "region", display_name: "Region", is_time_dim: false, is_hidden: false },
  { id: "units", name: "units", display_name: "Units", data_type: "INTEGER", is_hidden: false },
  { id: "day", name: "day", display_name: "Day", data_type: "timestamp", is_time_dim: true, is_hidden: false },
  { id: "district", name: "district", display_name: "District", is_time_dim: false, is_hidden: false },
] as Dimension[];
const empty: never[] = [];
const personas = [{ id: "narrow", name: "Narrow persona" }];
const matrix = { measures: {}, multi_measure: null };

vi.mock("../../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../../api/hooks")>(),
  useModel: () => ({ data: model }),
  useDimensions: () => ({ data: dimensions }),
  useHierarchiesWithLevels: () => ({ data: empty }),
  useFieldCompatibility: (...args: unknown[]) => {
    filterContext.compatibility(...args);
    if (filterContext.chosenPending && (args[3] as string[]).length && !(args[4] as string[]).includes("district"))
      return { data: undefined, isLoading: true, isError: false };
    // Only the picker's list asks about fields that were not chosen.
    if (filterContext.pickerListPending && (args[4] as string[]).includes("district"))
      return { data: undefined, isLoading: true, isError: false };
    return { data: matrix, isLoading: false, isError: false };
  },
  usePersonas: () => ({ data: personas, isLoading: false }),
}));
vi.mock("../../../hooks/useModelTranslations", () => ({
  useModelTranslations: () => ({ data: empty }),
}));
vi.mock("../../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../../api/client")>(),
  authApi: { me: async () => ({ id: "reader" }) },
  modelsApi: { get: async () => model },
  measuresApi: { list: async () => measures },
  personasApi: { list: async () => personas },
  factGroupsApi: { list: async () => [] },
  fieldCompatibilityApi: { surface: vi.fn<typeof import("../../../api/client").fieldCompatibilityApi.surface>(async (_project, modelId, scope) => ({
    model_id: modelId, deployed_version_id: "v1", measures: ["amount"], composite_operand_models: {},
    persona_id: scope.personaId ?? null, fact_group_id: scope.factGroupId ?? null,
    dimensions: ["region"], filter_dimensions: ["region", "day", "units"], hierarchies: ["North path"],
    measure_names: ["amount"], dimension_names: ["region"], columns: [], user_defined_attributes: [], targets: [],
  })), get: async (_project, modelId, scope) => ({
    ...matrix, status: "compatible",
    field_surface: { model_id: modelId, deployed_version_id: "v1", persona_id: scope?.personaId,
      fact_group_id: scope?.factGroupId, measures: ["amount"], dimensions: dimensions.map(dimension => dimension.id),
      filter_dimensions: ["region", "day", "units"], hierarchies: ["North path"] },
  }) },
  queryRouterApiClient: { drillOptions: vi.fn(), drillThrough: vi.fn(), execute: vi.fn(), validate: async () => ({ ok: true, errors: [], warnings: [] }) },
  scratchpadApi: { list: vi.fn() },
  glossaryApi: { list: async () => empty },
  pivotViewsApi: { list: vi.fn(), create: vi.fn() },
}));
vi.mock("../../Builder/UnsavedDeployWarning", () => ({ default: () => null }));
vi.mock("./controls/SlicerBar", () => ({ default: (props: { onChange: (slicers: Slicer[]) => void }) => {
  filterContext.changeSlicers = props.onChange;
  return null;
} }));
vi.mock("./drawer/CalcDrillThroughDrawer", () => ({ default: () => null }));
vi.mock("./export/download", async (importOriginal) => ({
  ...await importOriginal<typeof import("./export/download")>(), downloadText: vi.fn(),
}));

import MeasureQueryPanel from ".";
import { memberKey } from "./pivot";
import { fieldCompatibilityApi, measuresApi, PIVOT_VIEW_CONFIG_VERSION, pivotViewsApi, queryRouterApiClient, scratchpadApi, type PivotSort, type PivotView } from "../../../api/client";
import { downloadText } from "./export/download";
import { TOTALS_REQUEST_LIMIT } from "./subtotalRequery";

const result = {
  columns: ["region", "amount__sum__0"],
  rows: [{ region: "restricted marker", amount__sum__0: 7 }],
  rows_returned: 1, route_type: "source", execution_ms: 1, bytes_processed: 0,
  trace: { stages: [] },
} as unknown as ExecuteResponse;

function ActivePanel() {
  const activePanel = useBuilderStore((state) => state.activePanel);
  return activePanel === "measure-query" ? <MeasureQueryPanel /> : null;
}

function mount(search = "") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <I18nContext.Provider value={en}>
        <MemoryRouter initialEntries={["/projects/project/models/model" + search]}>
          <Routes><Route path="/projects/:projectId/models/:modelId" element={<ActivePanel />} /></Routes>
        </MemoryRouter>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

async function selectNarrowPersona() {
  const edit = screen.queryByRole("button", { name: "Edit" });
  if (edit) fireEvent.click(edit);
  fireEvent.mouseDown(await screen.findByRole("combobox", { name: "Persona" }));
  fireEvent.click(await screen.findByRole("option", { name: "Narrow persona" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
}

beforeEach(() => {
  localStorage.setItem("tess.systemDefaults.v2", JSON.stringify(browserDefaults));
  measures[0].semi_additive_behavior = null;
  filterContext.compatibility.mockClear();
  filterContext.changeSlicers = null;
  filterContext.pickerListPending = false;
  filterContext.chosenPending = false;
  vi.mocked(fieldCompatibilityApi.surface).mockReset();
  vi.mocked(queryRouterApiClient.execute).mockReset();
  vi.mocked(pivotViewsApi.list).mockReset().mockResolvedValue(empty);
  vi.mocked(scratchpadApi.list).mockReset().mockResolvedValue(empty);
  vi.mocked(pivotViewsApi.create).mockReset();
  vi.mocked(downloadText).mockClear();
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "blob:owned") });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
  useBuilderStore.setState({ activePanel: "measure-query", workingPrincipal: null, workingSelections: {}, pivotState: {
    measureId: "amount", measureSelections: [{ measureId: "amount", agg: "SUM" }],
    rowDimIds: ["region"], colDimIds: [], slicers: [], forceLive: false, executeResult: null, error: null,
    executedQuery: null,
  } });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function runPivot() {
  // Limit repeated lookups to the two buttons while the grid and picker mount.
  const run = await screen.findByText("Run", { selector: "button" });
  await waitFor(() => expect(run).toBeEnabled());
  await act(async () => { fireEvent.click(run); });
  await screen.findByText("Export", { selector: "button" });
}

it("keeps a refused drill closed to paging, stale hierarchies and export, then drills a supported range", async () => {
  const records = [
    { region: "North", units: 1, day: "2024-01-30 12:00:00", amount: 10 },
    { region: "North", units: 1, day: "2024-01-31 15:00:00", amount: 20 },
    { region: "South", units: 1, day: "2024-01-30 12:00:00", amount: 40 },
    { region: "North", units: 0, day: "2024-01-30 14:00:00", amount: 80 },
  ];
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue({
    ...result, rows_returned: 2,
    rows: [{ region: "North", amount__sum__0: 10 }, { region: "South", amount__sum__0: 40 }],
  });
  const options = vi.mocked(queryRouterApiClient.drillOptions).mockResolvedValue({ hierarchies: [] });
  const drill = vi.mocked(queryRouterApiClient.drillThrough).mockImplementation(async (_, request) => {
    const rows = records.filter(row =>
      request.grouping_levels?.every(level => level.value === row.region) &&
      request.filters?.every(f => f.column === "units" ? f.op === "gte" && row.units >= Number(f.value)
        : f.op === "gte" ? row.day >= String(f.value) : row.day < String(f.value)));
    return {
      columns: ["region", "day"], rows, rows_returned: rows.length, route_type: "source", execution_ms: 1,
      bytes_processed: 0, drill_mode: "leaf", drill_dimension: null, hierarchy_path: [],
      drillable_hierarchies: [], page: { cursor: "", next_cursor: null, has_more: false },
    };
  });
  const exclude: Slicer = { dimensionId: "day", op: "ne", values: ["2024-01-31"] };
  const range: Slicer = { dimensionId: "day", op: "between", values: ["2024-01-30", "2024-01-30"] };
  const openCell = async (slicer: Slicer, amount: string) => {
    const edit = screen.queryByText("Edit");
    if (edit) fireEvent.click(edit);
    act(() => filterContext.changeSlicers!([slicer, { dimensionId: "units", op: "gt", values: ["1E-5"] }]));
    const run = screen.getByRole("button", { name: "Run" });
    await waitFor(() => expect(run).toBeEnabled());
    await act(async () => { fireEvent.click(run); });
    const cell = screen.getAllByText(amount)[0];
    await act(async () => { fireEvent.click(cell); });
  };
  const close = () => fireEvent.click(screen.getByRole("button", { name: "Close drill-through" }));
  const pageSize = () => screen.getByRole("combobox", { name: "Page size" });
  const csv = () => screen.getByRole("button", { name: "Export current page to CSV" });
  const checkRefusal = async () => {
    await openCell(exclude, "10");
    fireEvent.mouseDown(pageSize());
    expect(screen.queryByRole("option", { name: "100" })).toBeNull();
    expect(screen.getByText(/Drill-through cannot apply/)).toBeVisible();
    expect(screen.queryByText("South path")).toBeNull();
    expect(csv()).toBeDisabled();
    expect(drill).not.toHaveBeenCalled();
    close();
  };

  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  await checkRefusal();
  expect(options).not.toHaveBeenCalled();
  options.mockResolvedValueOnce({ hierarchies: ["South path", "Other path"].map(name => ({
    hierarchy_id: name, hierarchy_name: name, current_level_name: "Region", next_level_name: "City",
  })) });
  await openCell(range, "40");
  await screen.findByText("South path");
  close();
  await checkRefusal();
  expect(options).toHaveBeenCalledTimes(1);

  options.mockResolvedValueOnce({ hierarchies: ["North path", "Other path"].map(name => ({
    hierarchy_id: name, hierarchy_name: name, current_level_name: "Region", next_level_name: "City",
  })) });
  await openCell(range, "10");
  const path = await screen.findByText("North path");
  await act(async () => { fireEvent.click(path); });
  expect(screen.queryByText(records[3].day)).toBeNull();
  expect(screen.getByText(records[0].day)).toBeVisible();
  fireEvent.mouseDown(pageSize());
  const largerPage = await screen.findByRole("option", { name: "100" });
  await act(async () => { fireEvent.click(largerPage); });
  expect(drill.mock.calls.map(([, request]) => request.limit)).toEqual([50, 100]);
  for (const [, request] of drill.mock.calls) {
    expect(request.hierarchy_id).toBe("North path");
    expect(request.grouping_levels).toEqual([{ column: "region", op: "eq", value: "North" }]);
    expect(request.filters).toEqual([
      { column: "day", op: "gte", value: "2024-01-30" },
      { column: "day", op: "lt", value: "2024-01-31" },
      { column: "units", op: "gte", value: 1 },
    ]);
  }
  fireEvent.click(csv());
  const exported = vi.mocked(downloadText).mock.calls[0][2];
  expect(exported).toContain(records[0].day);
  expect(exported).not.toContain(records[1].day);
  expect(exported).not.toContain("South");

  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  act(() => filterContext.changeSlicers!([exclude]));
  expect(screen.queryByRole("button", { name: "Export current page to CSV" })).toBeNull();
  expect(screen.queryByText(records[0].day)).toBeNull();
});

it("keeps the exact shading threshold through the editor and a saved view", async () => {
  const below = "9007199254740992.00";
  const threshold = "9007199254740992.25";
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue({
    ...result, rows: [{ region: "North", amount__sum__0: below }, { region: "South", amount__sum__0: threshold }],
  } as ExecuteResponse);
  vi.mocked(pivotViewsApi.create).mockImplementation(async (_project, modelId, input) => {
    const saved: PivotView = {
      ...input, config: JSON.parse(JSON.stringify(input.config)), id: "saved", model_id: modelId,
      is_shared: false, is_owner: true, can_edit: true, created_by: "reader", created_at: "", updated_at: "",
    };
    vi.mocked(pivotViewsApi.list).mockResolvedValue([saved]);
    return saved;
  });
  const colors = () => [below, threshold].map(text =>
    getComputedStyle(screen.getAllByText(text)[0].closest("td")!).backgroundColor);
  const first = mount();
  await runPivot();
  fireEvent.click(screen.getByText("Options"));
  fireEvent.mouseDown(await screen.findByRole("combobox", { name: "Cell shading" }));
  fireEvent.click(await screen.findByRole("option", { name: "Threshold" }));
  const input = await screen.findByLabelText("Threshold value") as HTMLInputElement;
  fireEvent.change(input, { target: { value: threshold } });
  expect(input).toHaveValue(threshold);
  expect(colors()).toEqual(["rgb(255, 204, 204)", "rgb(204, 255, 204)"]);
  fireEvent.click(screen.getByText("Views"));
  fireEvent.change(screen.getByRole("textbox", { name: "New view name" }), { target: { value: "Exact" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("Views (1)");
  first.unmount();
  mount();
  fireEvent.click(await screen.findByText("Views (1)"));
  fireEvent.click(await screen.findByText("Exact"));
  await runPivot();
  await waitFor(() => expect(colors()).toEqual(["rgb(255, 204, 204)", "rgb(204, 255, 204)"]));
});

it("restores a fixed calculation without a choice and saves and shares only its model aggregation", async () => {
  vi.spyOn(measuresApi, "list").mockResolvedValue([{
    ...measures[0], measure_type: "calculated", calc_agg_mode: "expression_as_written", is_additive: false,
  }]);
  const stale = [{ measureId: "amount", agg: "MAX" }];
  const effective = [{ measureId: "amount", agg: "" }];
  const view = {
    id: "legacy", model_id: "model", name: "Regional margin", measure_id: "amount",
    row_dim_ids: ["region"], col_dim_ids: [], is_shared: false, is_owner: true, can_edit: true,
    created_by: "reader", created_at: "", updated_at: "",
    config: { configVersion: 2, measureSelections: stale },
  } satisfies PivotView;
  vi.mocked(pivotViewsApi.list).mockResolvedValue([view]);
  vi.mocked(pivotViewsApi.create).mockResolvedValue(view);
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue({
    ...result, columns: ["region", "amount__as_defined__0"], rows: [{ region: "North", amount__as_defined__0: 7 }],
  });
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", Object.create(navigator, { clipboard: { value: { writeText } } }));
  const saved = mount();
  await runPivot();
  fireEvent.click(await screen.findByText("Views (1)"));
  fireEvent.click(await screen.findByText(view.name));
  await waitFor(() => expect(useBuilderStore.getState().pivotState.measureSelections).toEqual(effective));
  await runPivot();
  fireEvent.click(screen.getByText("Views (1)"));
  fireEvent.change(screen.getByRole("textbox", { name: "New view name" }), { target: { value: "Resolved" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(vi.mocked(pivotViewsApi.create).mock.calls[0]?.[2].config?.measureSelections).toEqual(effective));
  saved.unmount();

  const search = new URLSearchParams({ r: "region", ms: JSON.stringify(stale) });
  for (const version of [undefined, PIVOT_VIEW_CONFIG_VERSION]) {
    useBuilderStore.getState().setPivotState({ measureId: "", measureSelections: [], executeResult: null });
    if (version) search.set("msv", String(version));
    const linked = mount(`?${search}`);
    await runPivot();
    writeText.mockClear();
    fireEvent.click(screen.getByText("Link"));
    const copied = new URL(writeText.mock.calls[0][0]);
    expect(JSON.parse(copied.searchParams.get("ms")!)).toEqual(effective);
    linked.unmount();
  }
});

it.each(["grand", "column"] as const)("keeps the original fixed calculation column for a %s sort in views and links", async kind => {
  vi.spyOn(measuresApi, "list").mockResolvedValue([{
    ...measures[0], measure_type: "calculated", calc_agg_mode: "expression_as_written", is_additive: false,
  }]);
  const repeated = kind === "column";
  const selections = (repeated ? ["MAX", ""] : ["MAX"]).map(agg => ({ measureId: "amount", agg }));
  const sort: PivotSort = {
    measure: { measureId: "amount", aggregation: repeated ? "AS_DEFINED" : "MAX", occurrence: 0 },
    target: repeated ? { kind: "column", columnKey: [memberKey(2024)], keyFormat: "typed" } : { kind: "grand" },
    direction: "desc",
  };
  const effective = selections.map(selection => ({ ...selection, agg: "" }));
  const translated = { ...sort, measure: { ...sort.measure, aggregation: "AS_DEFINED", occurrence: repeated ? 1 : 0 } };
  const view = {
    id: "margin", model_id: "model", name: "Ranked margin", measure_id: "amount",
    row_dim_ids: ["region", "district"], col_dim_ids: repeated ? ["day"] : [], is_shared: false,
    is_owner: true, can_edit: true, created_by: "reader", created_at: "", updated_at: "",
    config: { configVersion: PIVOT_VIEW_CONFIG_VERSION, measureSelections: selections, sort },
  } satisfies PivotView;
  vi.mocked(pivotViewsApi.list).mockResolvedValue([view]);
  vi.mocked(pivotViewsApi.create).mockResolvedValue(view);
  vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
    const values = (amount: number) => Object.fromEntries(
      [...raw_query.matchAll(/"amount" AS "([^"]+)"/g)].map(([, alias]) => [alias, amount]),
    );
    const column = raw_query.includes('"day"') ? { day: 2024 } : {};
    const rows = raw_query.includes('"district"') ? [
      { region: "Central", district: "East", ...column, ...values(0.1) },
      { region: "Central", district: "West", ...column, ...values(0.4) },
    ] : [{ ...column, ...values(0.25) }];
    return { ...result, columns: Object.keys(rows[0]), rows, rows_returned: rows.length } as ExecuteResponse;
  });
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", Object.create(navigator, { clipboard: { value: { writeText } } }));
  const search = new URLSearchParams({
    r: view.row_dim_ids.join(","), c: view.col_dim_ids.join(","), ms: JSON.stringify(selections),
    msv: String(PIVOT_VIEW_CONFIG_VERSION), ps: JSON.stringify(sort),
  });
  for (const source of ["view", "link"]) {
    const panel = mount(source === "view" ? "" : "?" + search);
    if (source === "view") {
      await runPivot();
      fireEvent.click(screen.getByText("Views (1)"));
      fireEvent.click(await screen.findByText(view.name));
    }
    await runPivot();
    await waitFor(() => {
      expect(screen.getByText("West").closest("tr")?.nextElementSibling).toContainElement(screen.getByText("East"));
      const headers = panel.container.querySelectorAll("th[aria-sort]");
      expect(headers[1]).toHaveAttribute("aria-sort", "descending");
    });
    writeText.mockClear();
    fireEvent.click(screen.getByText("Link"));
    const copied = new URL(writeText.mock.calls[0][0]);
    expect(JSON.parse(copied.searchParams.get("ms")!)).toEqual(effective);
    expect(JSON.parse(copied.searchParams.get("ps")!)).toEqual(translated);
    vi.mocked(pivotViewsApi.create).mockClear();
    fireEvent.click(screen.getByText("Views (1)"));
    fireEvent.change(screen.getByRole("textbox", { name: "New view name" }), { target: { value: "Resolved" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(vi.mocked(pivotViewsApi.create).mock.calls[0]?.[2].config).toMatchObject({
      measureSelections: effective, sort: translated,
    }));
    panel.unmount();
  }
});

it("keeps a legacy balance sort through aggregation review, saving and sharing", async () => {
  measures[0].semi_additive_behavior = "last_non_empty";
  const view = {
    id: "legacy", model_id: "model", name: "Regional balances", measure_id: "amount",
    row_dim_ids: ["region", "district"], col_dim_ids: [], is_shared: true,
    is_owner: false, can_edit: false, created_by: "author", created_at: "", updated_at: "",
    config: {
      configVersion: 2,
      measureSelections: ["SUM", "", ""].map(agg => ({ measureId: "amount", agg })),
      sort: { measure: { measureId: "amount", aggregation: "SUM", occurrence: 2 }, target: { kind: "grand" }, direction: "desc" },
    },
  } satisfies PivotView;
  vi.mocked(pivotViewsApi.list).mockResolvedValue([view]);
  vi.mocked(pivotViewsApi.create).mockImplementation(async (_project, _model, input) => {
    const saved: PivotView = { ...view, ...input, id: "saved", config: input.config ?? null };
    vi.mocked(pivotViewsApi.list).mockResolvedValue([view, saved]);
    return saved;
  });
  vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
    const projections = [...raw_query.matchAll(/(SUM\("amount"\)|"amount") AS "([^"]+)"/g)];
    const values = (closing: number, summed: number) => Object.fromEntries(
      projections.map(([, expression, alias]) => [alias, expression.startsWith("SUM") ? summed : closing]),
    );
    let rows: Record<string, unknown>[];
    if (raw_query.includes('GROUP BY "region", "district"')) {
      rows = [
        { region: "Central", district: "North", ...values(30, 40) },
        { region: "Central", district: "South", ...values(35, 35) },
      ];
    } else if (raw_query.includes('GROUP BY "region"')) {
      rows = [{ region: "Central", ...values(30, 75) }];
    } else {
      rows = [values(30, 75)];
    }
    return { ...result, columns: Object.keys(rows[0]), rows } as ExecuteResponse;
  });
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", Object.create(navigator, { clipboard: { value: { writeText } } }));

  const checkAnswer = async (container: HTMLElement) => {
    await waitFor(() => {
      const sorted = Array.from(container.querySelectorAll('th[aria-sort]'));
      expect(sorted.map(th => th.getAttribute("aria-sort"))).toEqual([
        "none", "none", "none", "none", "none", "descending",
      ]);
      const cells = container.querySelectorAll('[data-total-kind="grand-grand"]');
      expect(Array.from(cells, cell => cell.textContent)).toEqual(["75", "30", "30"]);
      const grid = within(container);
      expect(grid.getByText("South", { selector: "td bdi" }).closest("tr")?.nextElementSibling)
        .toContainElement(grid.getByText("North", { selector: "td bdi" }));
    });
  };
  const first = mount();
  await runPivot();
  fireEvent.click(await screen.findByText("Views (1)", { selector: "button" }));
  fireEvent.click(await screen.findByText(view.name));
  const choice = await screen.findByLabelText("Amount (column 1)", { selector: '[role="combobox"]' });
  fireEvent.mouseDown(choice);
  fireEvent.click(await screen.findByText("SUM", { selector: '[role="option"]' }));
  fireEvent.click(await screen.findByText("Confirm aggregations", { selector: "button" }));
  await runPivot();
  await checkAnswer(first.container);

  fireEvent.click(screen.getByText("Views (1)", { selector: "button" }));
  const name = screen.getByLabelText("New view name");
  const views = within(name.closest<HTMLElement>('[role="dialog"]')!);
  fireEvent.change(name, { target: { value: "Resolved balances" } });
  fireEvent.click(views.getByText("Save", { selector: "button" }));
  fireEvent.click(await screen.findByText("Views (2)", { selector: "button" }));
  fireEvent.click(await screen.findByText("Resolved balances"));
  await runPivot();
  await checkAnswer(first.container);
  fireEvent.click(screen.getByText("Link", { selector: "button" }));
  const copied = new URL(writeText.mock.calls[0][0]);
  first.unmount();

  useBuilderStore.getState().setPivotState({
    colDimIds: ["day"], slicers: [{ dimensionId: "region", op: "eq", values: ["North"] }], forceLive: true,
  });
  vi.mocked(queryRouterApiClient.execute).mockClear();
  const linked = mount(copied.search);
  await runPivot();
  await checkAnswer(linked.container);
  const [linkedRequest] = vi.mocked(queryRouterApiClient.execute).mock.calls[0];
  expect(linkedRequest.raw_query).not.toContain(" WHERE ");
  expect(linkedRequest.force_route).toBeUndefined();
});

it("uses effective execution slicers as compatibility context and refreshes it on activation", async () => {
  // Bug-11944: an empty IN slicer emits no execution predicate.
  mount();
  await waitFor(() => expect(filterContext.changeSlicers).not.toBeNull());
  act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "in", values: [] }]));
  expect(filterContext.compatibility.mock.lastCall?.[7]).toEqual([]);
  act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "in", values: [""] }]));
  expect(filterContext.compatibility.mock.lastCall?.[7]).toEqual(["region"]);
  act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "between", values: ["A"] }]));
  expect(filterContext.compatibility.mock.lastCall?.[7]).toEqual([]);
  act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "is_null", values: [] }]));
  expect(filterContext.compatibility.mock.lastCall?.[7]).toEqual(["region"]);
});

it("runs the chosen fields while the list for the whole picker is still loading", async () => {
  filterContext.pickerListPending = true;
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);
  mount();
  const run = await screen.findByRole("button", { name: "Run" });
  await waitFor(() => expect(run).toBeEnabled());
  fireEvent.click(run);
  expect(await screen.findByText("restricted marker")).toBeVisible();
});

it("asks for the whole picker's list only after the chosen fields are judged", async () => {
  filterContext.chosenPending = true;
  mount();
  const judged = (field: string) => filterContext.compatibility.mock.calls.some(
    (call) => (call[3] as string[]).length > 0 && (call[4] as string[]).includes(field));
  await waitFor(() => expect(judged("region")).toBe(true));
  expect(await screen.findByRole("button", { name: "Run" })).toBeDisabled();
  expect(judged("district")).toBe(false);
});

it("refuses an excessive numeric filter without submitting a broader query", async () => {
  const original = dimensions[0];
  dimensions[0] = { ...original, data_type: "numeric" };
  try {
    mount();
    const run = await screen.findByRole("button", { name: "Run" });
    await waitFor(() => expect(run).toBeEnabled());
    act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "eq", values: ["1E-9007199254740991"] }]));
    await waitFor(() => expect(run).toBeEnabled());
    fireEvent.click(run);
    expect(await screen.findByText(/numeric filter is outside/i)).toBeVisible();
    expect(queryRouterApiClient.execute).not.toHaveBeenCalled();
  } finally {
    dimensions[0] = original;
  }
});

it("shows only the views authorized by the current persona", async () => {
  const shared = {
    id: "view", name: "Broad pivot", is_shared: true, is_owner: false,
    row_dim_ids: [], col_dim_ids: [],
  } as unknown as PivotView;
  let deliverNarrow!: (views: PivotView[]) => void;
  const narrowViews = new Promise<PivotView[]>(resolve => { deliverNarrow = resolve; });
  vi.mocked(pivotViewsApi.list).mockImplementation(async (_project, _model, scope) =>
    scope?.personaId === "narrow" ? narrowViews : [shared],
  );
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);
  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  fireEvent.click(await screen.findByRole("button", { name: "Saved pivot views" }));
  await screen.findByText("Broad pivot");
  act(() => useBuilderStore.getState().setWorkingSelection("project", "model", { personaId: "narrow" }));
  expect(screen.queryByText("Broad pivot")).not.toBeInTheDocument();
  await waitFor(() => expect(vi.mocked(pivotViewsApi.list).mock.lastCall?.[2]).toMatchObject({
    personaId: "narrow",
  }));
  await act(async () => deliverNarrow([{ ...shared, name: "Narrow pivot" }]));
  await screen.findByText("Narrow pivot");
  expect(screen.queryByText("Broad pivot")).not.toBeInTheDocument();
});

it("uses foreign choices for saved pivots while editing a native-only pivot", async () => {
  const shared = {
    id: "view", name: "Composite pivot", is_shared: true, is_owner: false,
    measure_id: "composite", row_dim_ids: [], col_dim_ids: [],
  } as unknown as PivotView;
  vi.mocked(pivotViewsApi.list).mockImplementation(async (_project, _model, scope) =>
    scope?.modelPersonas?.foreign === "narrow" && scope?.modelFactGroups?.foreign === "plan" ? [shared] : [],
  );
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);
  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  fireEvent.click(await screen.findByRole("button", { name: "Saved pivot views" }));
  expect(screen.queryByText("Composite pivot")).not.toBeInTheDocument();
  act(() => useBuilderStore.getState().setWorkingSelection("project", "foreign", {
    personaId: "narrow", factGroupId: "plan",
  }));
  await screen.findByText("Composite pivot");
});

it("restores a model-only saved pivot when the scratchpad request fails", async () => {
  const view = {
    id: "view", name: "Amount by region", is_shared: true, is_owner: false,
    measure_id: "amount", row_dim_ids: [], col_dim_ids: ["region"],
    config: { configVersion: 3, measureSelections: [{ measureId: "amount", agg: "" }] },
  } as PivotView;
  vi.mocked(scratchpadApi.list).mockRejectedValue(new Error("Scratchpad unavailable"));
  vi.mocked(pivotViewsApi.list).mockResolvedValue([view]);
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);

  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  fireEvent.click(await screen.findByRole("button", { name: "Saved pivot views" }));
  fireEvent.click(await screen.findByText(view.name));

  await waitFor(() => {
    expect(useBuilderStore.getState().pivotState).toMatchObject({
      measureSelections: view.config!.measureSelections,
      rowDimIds: [],
      colDimIds: ["region"],
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });
});

it("keeps restoration open for a refused composite when the scratchpad request fails", async () => {
  const view = {
    id: "view", name: "Margin by region", is_shared: false, is_owner: true,
    measure_id: "margin", row_dim_ids: [], col_dim_ids: ["region"],
    config: { configVersion: 3, measureSelections: [{ measureId: "margin", agg: "" }] },
  } as PivotView;
  const discovery = vi.mocked(fieldCompatibilityApi.surface);
  const discover = discovery.getMockImplementation()!;
  discovery.mockImplementationOnce(async (...args) => ({
    ...await discover(...args),
    composite_operand_models: { margin: ["foreign"] },
  }));
  vi.mocked(scratchpadApi.list).mockRejectedValue(new Error("Scratchpad unavailable"));
  vi.mocked(pivotViewsApi.list).mockResolvedValue([view]);
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);

  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  fireEvent.click(await screen.findByRole("button", { name: "Saved pivot views" }));
  fireEvent.click(await screen.findByText(view.name));

  await waitFor(() => {
    const dialog = screen.getByRole("dialog", { name: "Saved Pivot Views" });
    expect(within(dialog).getByText("Could not load the measures needed to open this pivot.")).toBeVisible();
  });
  expect(screen.getByText("Run").closest("button")).toBeDisabled();
  expect(useBuilderStore.getState().pivotState).toMatchObject({
    measureSelections: [{ measureId: "amount", agg: "SUM" }],
    rowDimIds: ["region"],
    colDimIds: [],
  });
});

it.each([3, 2] as const)("retries a failed scratchpad request when restoring a version %s pivot that uses it", async (configVersion) => {
  const scratchpadMeasure = {
    id: "personal-amount", model_id: model.id, name: "personal_amount", display_name: null,
    expression: "amount", data_type: "numeric", format: null, created_by: "reader",
    created_at: "", updated_at: "",
  };
  const view = {
    id: "view", name: "Personal amount by region", is_shared: false, is_owner: true,
    measure_id: "", row_dim_ids: [], col_dim_ids: ["region"],
    config: { configVersion, measureSelections: [{ measureId: scratchpadMeasure.id, agg: "" }] },
  } as PivotView;
  vi.mocked(scratchpadApi.list)
    .mockRejectedValueOnce(new Error("Scratchpad unavailable"))
    .mockResolvedValue([scratchpadMeasure]);
  vi.mocked(pivotViewsApi.list).mockResolvedValue([view]);
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);

  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  fireEvent.click(await screen.findByRole("button", { name: "Saved pivot views" }));
  fireEvent.click(await screen.findByText(view.name));
  await screen.findByText("Could not load the measures needed to open this pivot.");
  expect(useBuilderStore.getState().pivotState.colDimIds).toEqual([]);

  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => {
    expect(useBuilderStore.getState().pivotState).toMatchObject({
      measureSelections: view.config!.measureSelections,
      colDimIds: ["region"],
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });
});

it.each(["slicers", "Force Live"])("restores a pivot run with %s after switching panels", async (input) => {
  const requests = vi.mocked(queryRouterApiClient.execute);
  requests.mockResolvedValue(result);
  const navigate = useBuilderStore.getState().navigateToPanel;
  const openSetup = () => {
    const edit = screen.queryByRole("button", { name: "Edit" });
    if (edit) fireEvent.click(edit);
  };
  const setRegion = (region: string) => {
    openSetup();
    act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "eq", values: [region] }]));
  };
  const setExecutionMode = async (label: string) => {
    openSetup();
    fireEvent.click(screen.getByRole("button", { name: "Execution mode" }));
    fireEvent.click(await screen.findByRole("radio", { name: new RegExp(label) }));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  };
  const switchPanels = () => {
    act(() => navigate("measures"));
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
    act(() => navigate("measure-query"));
  };

  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  if (input === "slicers") setRegion("North");
  else await setExecutionMode("Force live");
  await runPivot();
  const [executedRequest] = requests.mock.calls[0];
  if (input === "slicers") expect(executedRequest.raw_query).toContain(`"region" = 'North'`);
  else expect(executedRequest.force_route).toBe("source");

  fireEvent.click(screen.getByText("Options"));
  fireEvent.click(await screen.findByLabelText("Grand totals"));
  expect(screen.getByLabelText("Grand totals")).not.toBeChecked();

  switchPanels();
  expect(await screen.findByText("restricted marker")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Export" })).toBeInTheDocument();
  expect(requests).toHaveBeenCalledTimes(1);
  // Bug-15735, Bug-15736: display choices and the answer's SQL return with it.
  fireEvent.click(screen.getByText("Options"));
  expect(await screen.findByLabelText("Grand totals")).not.toBeChecked();
  fireEvent.click(screen.getByText("Save", { selector: "button" }));
  expect(await screen.findByLabelText("SQL")).toHaveValue(executedRequest.raw_query);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

  if (input === "slicers") setRegion("South");
  else await setExecutionMode("Auto");
  const staleMessage = "The pivot query changed since the last run. Click Run to refresh the pivot.";
  expect(screen.getByText(staleMessage)).toBeInTheDocument();
  switchPanels();
  await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
  expect(screen.getByText(staleMessage)).toBeInTheDocument();
  expect(screen.queryByText("restricted marker")).toBeNull();
  expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  expect(requests).toHaveBeenCalledTimes(1);

  await runPivot();
  const [editedRequest] = requests.mock.calls[1];
  if (input === "slicers") expect(editedRequest.raw_query).toContain(`"region" = 'South'`);
  else expect(editedRequest.force_route).toBeUndefined();
});

describe("current persona owns the mounted pivot export", () => {
  it("keeps duplicate column formats through aggregation and order edits until the persona changes", async ({ onTestFinished }) => {
    const original = measures[0].format;
    measures[0].format = "percent";
    onTestFinished(() => { measures[0].format = original; });
    useBuilderStore.getState().setPivotState({ measureSelections: [
      { measureId: "amount", agg: "SUM" }, { measureId: "amount", agg: "SUM" },
    ] });
    const response = (first: string, second: string) => ({
      ...result, columns: ["region", first, second], rows: [{ region: "North", [first]: 1.2345, [second]: 1.2345 }],
    });
    vi.mocked(queryRouterApiClient.execute).mockResolvedValue(response("amount__avg__0", "amount__sum__1"));
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    const format = (index: number, name: RegExp) => {
      fireEvent.click(screen.getAllByRole("button", { name: "Edit measure format" })[index]);
      fireEvent.click(screen.getByRole("menuitem", { name }));
    };
    const aggregate = (name: string) => {
      fireEvent.mouseDown(screen.getAllByRole("combobox", { name: "Aggregation for Amount" })[0]);
      fireEvent.click(screen.getByRole("option", { name }));
    };
    format(0, /^Decimal 1dp/);
    format(1, /^Decimal 3dp/);
    aggregate("AVG");
    await runPivot();
    expect(screen.getByText("North").closest("tr")).toHaveTextContent(/1\.2\s*1\.235/);
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    format(0, /^None/);
    aggregate("SUM");
    fireEvent.click(screen.getAllByRole("button", { name: "Move down" })[0]);
    vi.mocked(queryRouterApiClient.execute).mockResolvedValue(response("amount__sum__0", "amount__sum__1"));
    await runPivot();
    expect(screen.getByText("North").closest("tr")).toHaveTextContent(/1\.235\s*1\.2345/);
    await selectNarrowPersona();
    await runPivot();
    expect(screen.getByText("North").closest("tr")).toHaveTextContent(/123%\s*123%/);
  });

  it("lets a viewer format the grid without changing the model, rerunning or scaling CSV", async () => {
    vi.mocked(queryRouterApiClient.execute).mockResolvedValue({
      ...result, rows: [{ region: "North", amount__sum__0: 0.25 }, { region: "South", amount__sum__0: null }],
    });
    mount("?ecm=zero");
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Edit measure format" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Percent (12%)" }));
    await runPivot();
    expect(screen.getByText("North").closest("tr")).toHaveTextContent("25%");
    expect(screen.getByText("South").closest("tr")).toHaveTextContent("0");
    expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
    const csv = vi.mocked(downloadText).mock.calls[0][2];
    // The last value is the grand-total column, which the grid shows too.
    expect(csv).toContain("North,0.25,0.25\r\n");
    expect(csv).toContain("South,,\r\n");
  });

  it.each(["CSV", "JSON (raw result)", "Excel (.xlsx)", "CSV with member keys", "Excel with member keys (.xlsx)"])(
    "refuses a new %s artifact after current access is revoked", async (format) => {
      vi.mocked(queryRouterApiClient.execute).mockResolvedValueOnce(result).mockRejectedValueOnce({
        response: { status: 403, data: { detail: "Access denied" } },
      });
      mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
      fireEvent.click(screen.getByRole("button", { name: "Run" }));
      fireEvent.click(await screen.findByRole("button", { name: "Export" }));
      fireEvent.click(screen.getByRole("menuitem", { name: format }));
      await waitFor(() => expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(2));
      expect(downloadText).not.toHaveBeenCalled();
      expect(URL.createObjectURL).not.toHaveBeenCalled();
      expect(useBuilderStore.getState().pivotState.executeResult).toBeNull();
      await screen.findByRole("alert");
    },
  );

  // Bug-19218: the refreshed answer of an export can pass the limit the shown one kept.
  it.each([
    [false, /would render 2 cells, above the limit of 1/],
    [true, /more than 1 cells/],
  ])("explains an export refused for the cell limit (truncated=%s)", async (truncated, message) => {
    const current = defaults.getSystemDefaults()!;
    const settings = vi.spyOn(defaults, "getSystemDefaults").mockReturnValue({ ...current, pivotMaxCells: 1 });
    onTestFinished(() => { settings.mockRestore(); });
    vi.mocked(queryRouterApiClient.execute).mockResolvedValueOnce(result).mockResolvedValueOnce({
      ...result, truncated, rows: [...result.rows, { region: "South", amount__sum__0: 3 }],
    } as unknown as ExecuteResponse);
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(downloadText).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  });

  it("exports the newly authorized rows and totals, not the warmed population", async () => {
    vi.mocked(queryRouterApiClient.execute).mockResolvedValueOnce(result).mockResolvedValueOnce({
      ...result, rows: [{ region: "permitted marker", amount__sum__0: 3 }],
    } as unknown as ExecuteResponse);
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
    const csv = vi.mocked(downloadText).mock.calls[0][2];
    expect(csv).toContain("permitted marker,3");
    expect(csv).toContain("Grand Total,3");
    expect(csv).not.toContain("restricted marker");
    expect(csv).not.toContain(",7");
    expect(useBuilderStore.getState().pivotState.executeResult).toMatchObject({
      rows: [{ region: "permitted marker", amount__sum__0: 3 }],
    });
    expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(2);
  });

  it("refreshes non-additive export grains without reusing or refetching old totals", async () => {
    useBuilderStore.getState().setPivotState({ measureSelections: [{ measureId: "amount", agg: "AVG" }] });
    let exporting = false;
    vi.mocked(queryRouterApiClient.execute).mockImplementation(async (request) => ({
      ...result,
      columns: request.raw_query.includes("GROUP BY") ? ["region", "amount__avg__0"] : ["amount__avg__0"],
      rows: request.raw_query.includes("GROUP BY")
        ? [{ region: exporting ? "permitted marker" : "restricted marker", amount__avg__0: exporting ? 3 : 7 }]
        : [{ amount__avg__0: exporting ? 2 : 7 }],
    } as unknown as ExecuteResponse));
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("button", { name: "Export" });
    // Main detail plus the two displayed grand-total grains of a one-level row axis.
    await waitFor(() => expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(3));
    exporting = true;
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
    const csv = vi.mocked(downloadText).mock.calls[0][2];
    expect(csv).toContain("permitted marker,3");
    expect(csv).toContain("Grand Total,2");
    expect(csv).not.toContain("restricted marker");
    expect(csv).not.toContain(",7");
    expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(6);
  });

  it.each(["Subtotals", "Grand totals"])("fills newly enabled %s while preserving the export layout", async option => {
    const enableSub = option === "Subtotals";
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    let exporting = false;
    let fresh = false;
    vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
      const detail = raw_query.endsWith('GROUP BY "region", "day"');
      if (detail && exporting) {
        await pending;
        fresh = true;
      }
      const region = fresh ? "North" : "Old";
      const rows = detail
        ? [{ region, day: 1, amount__avg__0: 8 }, { region, day: 2, amount__avg__0: 12 }]
        : raw_query.endsWith('GROUP BY "region"')
          ? [{ region, amount__avg__0: fresh ? 17 : 7 }] : [{ amount__avg__0: fresh ? 23 : 3 }];
      return { ...result, columns: Object.keys(rows[0]), rows } as ExecuteResponse;
    });
    const sort = { measure: { measureId: "amount", aggregation: "AVG", occurrence: 0 },
      target: { kind: "grand" }, direction: "desc" };
    const { container } = mount(`?${new URLSearchParams({
      ps: JSON.stringify(sort),
      r: "region,day", sub: enableSub ? "0" : "1", gt: enableSub ? "1" : "0",
      msv: String(PIVOT_VIEW_CONFIG_VERSION), ms: JSON.stringify([{ measureId: "amount", agg: "AVG" }]),
    })}`);
    await runPivot();
    fireEvent.click(screen.getByText("Options"));
    const toggle = await screen.findByText(option);
    exporting = true;
    // The closing saved-view dialog hides the page until its transition ends.
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    fireEvent.click(toggle);
    await act(async () => release());
    await waitFor(() => expect(downloadText).toHaveBeenCalledOnce());
    const csv = vi.mocked(downloadText).mock.calls[0][2];
    expect(csv).toContain(enableSub ? "Grand Total" : "North Total");
    expect(csv).not.toContain(enableSub ? "North Total" : "Grand Total");
    // The sorted grand column is still needed when it is hidden in the export.
    // It is written when grand totals are shown.
    expect(csv.split("\r\n").slice(1, 3)).toEqual(
      enableSub ? ["North,2,12,12", "North,1,8,8"] : ["North,2,12", "North,1,8"],
    );
    await waitFor(() => {
      expect(container.querySelector('[data-total-kind="row-subtotal"]')).toHaveTextContent(/^17$/);
      expect(container.querySelector('[data-total-kind="grand-grand"]')).toHaveTextContent(/^23$/);
      expect(container.querySelector("table")).not.toHaveTextContent("…");
    });
  });

  it("shows pending and failed grain totals separately from empty totals and refuses the failed export", async () => {
    const detail = {
      ...result,
      columns: ["region", "day", "amount__avg__0"],
      rows: [{ region: "North", day: 1, amount__avg__0: 8 }, { region: "North", day: 2, amount__avg__0: 12 }],
    };
    const failure = new Error("Could not load the regional total");
    let failSubtotal!: (error: Error) => void;
    const pendingSubtotal = new Promise<ExecuteResponse>((_, reject) => { failSubtotal = reject; });
    let subtotalRequests = 0;
    vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
      if (raw_query.endsWith('GROUP BY "region"')) {
        if (++subtotalRequests === 1) return pendingSubtotal;
        throw failure;
      }
      if (!raw_query.includes(" GROUP BY ")) {
        return { ...result, columns: ["amount__avg__0"], rows: [], rows_returned: 0 };
      }
      return detail;
    });

    const search = new URLSearchParams({
      r: "region,day", sub: "1", ecm: "zero", msv: String(PIVOT_VIEW_CONFIG_VERSION),
      ms: JSON.stringify([{ measureId: "amount", agg: "AVG" }]),
    });
    const { container } = mount(`?${search}`);
    const subtotal = () => container.querySelector('[data-total-kind="row-subtotal"]');
    const grand = () => container.querySelector('[data-total-kind="grand-grand"]');

    await runPivot();
    expect(subtotal()).toHaveTextContent(/^…$/);
    expect(grand()).toHaveTextContent(/^…$/);
    await act(async () => failSubtotal(failure));
    await waitFor(() => {
      expect(subtotal()).toHaveTextContent(/^—$/);
      expect(grand()).toHaveTextContent(/^0$/);
    });
    expect(screen.getAllByText("8")[0]).toBeInTheDocument();
    expect(screen.getAllByText("12")[0]).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Export could not calculate the pivot totals.");
    expect(downloadText).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  });

  it("hides the old detail after a slicer edit and keeps late grains out of the newer result", async () => {
    useBuilderStore.getState().setPivotState({ measureSelections: [{ measureId: "amount", agg: "AVG" }] });
    let deliverOldGrand!: (value: ExecuteResponse) => void;
    const oldGrand = new Promise<ExecuteResponse>(resolve => { deliverOldGrand = resolve; });
    const requests = vi.mocked(queryRouterApiClient.execute);
    requests.mockImplementation(async ({ raw_query }) => {
      const south = raw_query.includes(`"region" = 'South'`);
      if (!raw_query.includes(" GROUP BY ")) {
        if (!south) return oldGrand;
        return { ...result, columns: ["amount__avg__0"], rows: [{ amount__avg__0: 17 }] };
      }
      return {
        ...result, columns: ["region", "amount__avg__0"],
        rows: [{ region: south ? "South detail" : "North detail", amount__avg__0: south ? 11 : 7 }],
      };
    });

    const { container } = mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "eq", values: ["North"] }]));
    await runPivot();
    expect(await screen.findByText("North detail")).toBeInTheDocument();
    await waitFor(() => expect(requests).toHaveBeenCalledTimes(3));
    const oldGrandSignal = requests.mock.calls[2][2];
    expect(requests.mock.calls.slice(0, 3).every(([request]) =>
      request.raw_query.includes(`"region" = 'North'`))).toBe(true);

    act(() => filterContext.changeSlicers!([{ dimensionId: "region", op: "eq", values: ["South"] }]));
    expect(screen.queryByText("North detail")).toBeNull();
    expect(screen.getByText("The pivot query changed since the last run. Click Run to refresh the pivot.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
    expect(requests).toHaveBeenCalledTimes(3);
    expect(oldGrandSignal?.aborted).toBe(true);

    await runPivot();
    expect(await screen.findByText("South detail")).toBeInTheDocument();
    const grand = () => container.querySelector('[data-total-kind="grand-grand"]');
    await waitFor(() => expect(grand()).toHaveTextContent(/^17$/));
    expect(requests.mock.calls.slice(3).every(([request]) =>
      request.raw_query.includes(`"region" = 'South'`))).toBe(true);

    await act(async () => deliverOldGrand({
      ...result, columns: ["amount__avg__0"], rows: [{ amount__avg__0: 99 }],
    }));
    expect(grand()).toHaveTextContent(/^17$/);
  });

  it.each([
    ["calculated", false, false],
    ["composite", false, false],
    ["calculated", false, true],
    ["composite", true, false],
  ] as const)("renders %s totals when the router refuses subtotal=%s and grand total=%s", async (
    measureType, refuseSubtotal, refuseGrandTotal,
  ) => {
    vi.spyOn(measuresApi, "list").mockResolvedValue([{
      ...measures[0], measure_type: measureType, expression: null, is_additive: false,
    }]);
    const undefinedAtGrain = {
      response: { status: 422, data: { detail: { error_type: "measure_undefined_at_grain" } } },
    };
    vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
      const alias = raw_query.match(/"amount" AS "([^"]+)"/)?.[1];
      if (!alias) throw new Error("Expected the authored measure by name");
      let rows: Record<string, unknown>[];
      if (raw_query.endsWith('GROUP BY "region", "day"')) {
        rows = [{ region: "North", day: 1, [alias]: 8 }, { region: "North", day: 2, [alias]: 12 }];
      } else if (raw_query.endsWith('GROUP BY "region"')) {
        if (refuseSubtotal) throw undefinedAtGrain;
        rows = [{ region: "North", [alias]: 11 }];
      } else if (raw_query.endsWith("GROUP BY ()")) {
        if (refuseGrandTotal) throw undefinedAtGrain;
        rows = [{ [alias]: 14 }];
      } else {
        throw new Error("Expected a grouped measure request");
      }
      return { ...result, columns: Object.keys(rows[0]), rows } as ExecuteResponse;
    });

    const search = new URLSearchParams({
      r: "region,day", sub: "1", msv: String(PIVOT_VIEW_CONFIG_VERSION),
      ms: JSON.stringify([{ measureId: "amount", agg: "" }]),
    });
    const { container } = mount(`?${search}`);
    await runPivot();
    await waitFor(() => {
      const subtotal = screen.getByText("Subtotal: North").closest("tr");
      expect(subtotal?.querySelector('[data-total-kind="row-subtotal"]')).toHaveTextContent(refuseSubtotal ? "—" : "11");
      expect(container.querySelector('[data-total-kind="grand-grand"]')).toHaveTextContent(refuseGrandTotal ? "—" : "14");
    });
  });

  it("orders rows by a hidden grand-total column in the grid and in a fresh export", async () => {
    const alias = "amount__avg__0";
    vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
      let rows: Record<string, unknown>[];
      if (raw_query.endsWith('GROUP BY "region", "district", "day"')) {
        rows = [{ region: "Central", district: "North", day: 1, [alias]: 1 },
          { region: "Central", district: "South", day: 1, [alias]: 5 },
          { region: "Central", district: "North", day: 2, [alias]: 9 }];
      } else if (raw_query.endsWith('GROUP BY "region", "district"')) {
        rows = [{ region: "Central", district: "North", [alias]: 2 }, { region: "Central", district: "South", [alias]: 6 }];
      } else {
        throw new Error("Only the detail and the sorted grand-total column are needed");
      }
      return { ...result, columns: Object.keys(rows[0]), rows } as ExecuteResponse;
    });
    const sort = { measure: { measureId: "amount", aggregation: "AVG", occurrence: 0 }, target: { kind: "grand" }, direction: "desc" };
    const { container } = mount(`?${new URLSearchParams({
      r: "region,district", c: "day", gt: "0", msv: String(PIVOT_VIEW_CONFIG_VERSION),
      ms: JSON.stringify([{ measureId: "amount", agg: "AVG" }]), ps: JSON.stringify(sort),
    })}`);
    await runPivot();
    // Within Central, South (grand total 6) comes before North (grand total 2).
    await waitFor(() => expect(screen.getByText("South").closest("tr")?.nextElementSibling)
      .toContainElement(screen.getByText("North")));
    expect(container.querySelector("[data-total-kind]")).toBeNull();

    // The page stays hidden from role lookups until the restore dialog has closed.
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
    const lines = vi.mocked(downloadText).mock.calls[0][2].trim().split("\r\n");
    expect(lines.slice(1)).toEqual(["Central,South,5,", "Central,North,1,9"]);
  });

  describe("supplementary totals of six non-additive columns", () => {
    const aliases = [0, 1, 2, 3, 4, 5].map(index => `amount__avg__${index}`);
    const undefinedAtGrain = {
      response: { status: 422, data: { detail: { error_type: "measure_undefined_at_grain" } } },
    };
    const atGrain = (rawQuery: string, columns: string[]) => {
      const values = (value: number) => Object.fromEntries(columns.map(alias => [alias, value]));
      const rows = rawQuery.endsWith('GROUP BY "region", "day"')
        ? [{ region: "North", day: 1, ...values(8) }, { region: "North", day: 2, ...values(12) }]
        : rawQuery.endsWith('GROUP BY "region"') ? [{ region: "North", ...values(11) }] : [values(14)];
      return { ...result, columns: Object.keys(rows[0]), rows } as ExecuteResponse;
    };
    const mountSix = () => mount(`?${new URLSearchParams({
      r: "region,day", sub: "1", msv: String(PIVOT_VIEW_CONFIG_VERSION),
      ms: JSON.stringify(aliases.map(() => ({ measureId: "amount", agg: "AVG" }))),
    })}`);
    const requested = (rawQuery: string) => [...rawQuery.matchAll(/ AS "(amount__avg__\d)"/g)].map(match => match[1]);

    it("asks per measure only after a measure's refusal, within the request limit, and keeps the other measures' totals", async () => {
      let calls = 0;
      let inFlight = 0;
      let maxInFlight = 0;
      let holding = true;
      const held: (() => void)[] = [];
      vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
        if (++calls === 1) return atGrain(raw_query, aliases);
        const columns = requested(raw_query);
        if (columns.length > 1) throw undefinedAtGrain;
        inFlight += 1;
        maxInFlight = Math.max(maxInFlight, inFlight);
        try {
          if (holding) await new Promise<void>(resolve => held.push(resolve));
          if (columns[0] === aliases[0]) throw undefinedAtGrain;
          return atGrain(raw_query, columns);
        } finally {
          inFlight -= 1;
        }
      });

      const { container } = mountSix();
      await runPivot();
      await waitFor(() => expect(held).toHaveLength(TOTALS_REQUEST_LIMIT));
      await act(async () => {
        holding = false;
        held.splice(0).forEach(release => release());
      });
      await waitFor(() => {
        const subtotals = screen.getByText("Subtotal: North").closest("tr")!
          .querySelectorAll('[data-total-kind="row-subtotal"]');
        // The detail column and the grand-total column, each with all six measures.
        const perMeasure = ["—", "11", "11", "11", "11", "11"];
        expect([...subtotals].map(cell => cell.textContent)).toEqual([...perMeasure, ...perMeasure]);
        const grand = container.querySelectorAll('[data-total-kind="grand-grand"]');
        expect([...grand].map(cell => cell.textContent)).toEqual(["—", "14", "14", "14", "14", "14"]);
      });
      // The detail, one shared request per grain, then each grain per measure.
      expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(1 + 3 + 3 * aliases.length);
      expect(maxInFlight).toBe(TOTALS_REQUEST_LIMIT);
    });

    it("shares the panel limit when exporting during pending display retries", async () => {
      let exporting = false;
      let detail = true;
      let active = 0;
      let peak = 0;
      let release!: () => void;
      const pending = new Promise<void>(resolve => { release = resolve; });
      vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
        if (detail) {
          detail = false;
          if (exporting) return atGrain(raw_query, aliases);
          return { ...result, rows: [{ region: "Old", day: 1, ...Object.fromEntries(aliases.map(a => [a, 1])) }],
            columns: ["region", "day", ...aliases] } as ExecuteResponse;
        }
        peak = Math.max(peak, ++active);
        try {
          if (!exporting && requested(raw_query).length > 1) throw undefinedAtGrain;
          await pending;
          return atGrain(raw_query, requested(raw_query));
        } finally {
          active--;
        }
      });
      mountSix();
      await runPivot();
      await waitFor(() => expect(active).toBe(TOTALS_REQUEST_LIMIT));
      exporting = true;
      detail = true;
      fireEvent.click(screen.getByRole("button", { name: "Export" }));
      await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: "CSV" })); });
      expect(detail).toBe(false);
      await act(async () => release());
      await waitFor(() => expect(downloadText).toHaveBeenCalledOnce());
      expect(peak).toBe(TOTALS_REQUEST_LIMIT);
      const csv = vi.mocked(downloadText).mock.calls[0][2];
      expect(csv).toContain("North,1,8,8,8,8,8,8");
      expect(csv).toContain("Grand Total,,14");
      expect(csv).not.toContain("Old");
    });

    it("does not ask per measure when a shared total request fails for another reason", async () => {
      vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
        if (vi.mocked(queryRouterApiClient.execute).mock.calls.length === 1) return atGrain(raw_query, aliases);
        throw new Error("The source is unavailable");
      });
      const { container } = mountSix();
      await runPivot();
      await waitFor(() => {
        const grand = container.querySelectorAll('[data-total-kind="grand-grand"]');
        expect([...grand].map(cell => cell.textContent)).toEqual(aliases.map(() => "—"));
      });
      expect(await screen.findByRole("alert")).toBeInTheDocument();
      expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(1 + 3);
      for (const [request] of vi.mocked(queryRouterApiClient.execute).mock.calls) {
        expect(requested(request.raw_query)).toEqual(aliases);
      }
    });
  });

  it.each([
    ["ordered link", "last_non_empty", "", 30, 30, "CSV"],
    ["legacy link", "first_non_empty", "", 10, 55, "CSV"],
    ["legacy saved view", "last_non_empty", "", 30, 30, "CSV"],
    ["saved override", "last_non_empty", "MIN", 10, 10, "CSV"],
    ["picker", "first_non_empty", "", 10, 55, "Excel (.xlsx)"],
    ["picker", "last_non_empty", "SUM", 40, 85, "CSV"],
  ] as const)("shows and exports the %s %s balance with aggregation %s", async (entry, behavior, agg, subtotal, total, format) => {
    measures[0].semi_additive_behavior = behavior;
    const fromSavedView = entry === "legacy saved view" || entry === "saved override";
    if (!fromSavedView) useBuilderStore.getState().setPivotState({ measureId: "", measureSelections: [] });
    const balances = [
      { region: "North", day: 1, amount: 10 },
      { region: "North", day: 2, amount: 30 },
      { region: "South", day: 1, amount: 45 },
    ];
    vi.mocked(queryRouterApiClient.execute).mockImplementation(async ({ raw_query }) => {
      const [, aggregation, alias] = raw_query.match(/(?:([A-Z]+)\("amount"\)|"amount") AS "([^"]+)"/)!;
      if (raw_query.includes('GROUP BY "region", "day"')) {
        return { ...result, columns: ["region", "day", alias], rows: balances.map(({ region, day, amount }) => ({
          region, day, [alias]: amount,
        })) } as ExecuteResponse;
      }
      const amountAtGrain = (facts: typeof balances) => {
        if (aggregation === "MIN") return Math.min(...facts.map(fact => fact.amount));
        if (aggregation === "SUM") return facts.reduce((sum, fact) => sum + fact.amount, 0);
        const days = facts.map(fact => fact.day);
        const day = behavior === "last_non_empty" ? Math.max(...days) : Math.min(...days);
        return facts.filter(fact => fact.day === day).reduce((sum, fact) => sum + fact.amount, 0);
      };
      if (raw_query.includes('GROUP BY "region"')) {
        const rows = ["North", "South"].map(region => ({ region, [alias]: amountAtGrain(balances.filter(fact => fact.region === region)) }));
        return { ...result, columns: ["region", alias], rows } as ExecuteResponse;
      }
      const rows = aggregation || raw_query.includes("GROUP BY ()")
        ? [{ [alias]: amountAtGrain(balances) }]
        : balances.map(fact => ({ [alias]: fact.amount }));
      return { ...result, columns: [alias], rows } as ExecuteResponse;
    });
    const search = new URLSearchParams({ r: "region,day", sub: "1" });
    if (entry === "ordered link") search.set("ms", JSON.stringify([{ measureId: "amount", agg: "SUM" }]));
    if (entry === "legacy link") {
      search.set("m", "amount");
      search.set("ao", JSON.stringify({ amount: "SUM" }));
    }
    if (fromSavedView) {
      vi.mocked(pivotViewsApi.list).mockResolvedValue([{
        id: "balance-view", model_id: "model", name: "Balances", measure_id: "amount",
        row_dim_ids: ["region", "day"], col_dim_ids: [], is_shared: true,
        is_owner: false, can_edit: false, created_by: "author", created_at: "", updated_at: "",
        config: entry === "legacy saved view"
          ? { showSubtotals: true, measureAggOverrides: { amount: "SUM" } }
          : { configVersion: 2, showSubtotals: true, measureSelections: [{ measureId: "amount", agg }] },
      }]);
    }
    const { container } = mount(`?${search}`);
    if (fromSavedView) {
      await runPivot();
      fireEvent.click(await screen.findByText("Views (1)"));
      fireEvent.click(await screen.findByText("Balances"));
    }
    if (entry === "ordered link" || entry === "legacy link" || entry === "legacy saved view") {
      fireEvent.click(await screen.findByRole("button", { name: "Confirm aggregations" }));
    } else if (entry === "picker") {
      fireEvent.click(await screen.findByRole("button", { name: /add measure/i }));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Amount" }));
      if (agg) {
        fireEvent.mouseDown(screen.getByRole("combobox", { name: /aggregation for amount/i }));
        fireEvent.click(await screen.findByRole("option", { name: agg }));
      }
    }
    const run = await screen.findByRole("button", { name: "Run" });
    await waitFor(() => expect(run).toBeEnabled());
    fireEvent.click(run);
    await waitFor(() => {
      expect(container.querySelector('[data-total-kind="grand-grand"]')).toHaveTextContent(String(total));
      expect(screen.getByText("Subtotal: North").closest("tr")?.querySelector('[data-total-kind="row-subtotal"]')).toHaveTextContent(String(subtotal));
    });
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    if (format === "Excel (.xlsx)") vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    fireEvent.click(screen.getByRole("menuitem", { name: format }));
    if (format === "CSV") {
      await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
      const csv = vi.mocked(downloadText).mock.calls[0][2];
      expect(csv).toContain(`North Total,,${subtotal}`);
      expect(csv).toContain(`Grand Total,,${total}`);
    } else {
      await waitFor(() => expect(URL.createObjectURL).toHaveBeenCalledTimes(1));
      const blob = vi.mocked(URL.createObjectURL).mock.calls[0][0];
      const buffer = await new Promise<ArrayBuffer>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result as ArrayBuffer);
        reader.onerror = () => reject(reader.error);
        reader.readAsArrayBuffer(blob as Blob);
      });
      const workbook = new ExcelJS.Workbook();
      await workbook.xlsx.load(buffer);
      const sheet = workbook.getWorksheet("Pivot")!;
      const northRow = sheet.getRows(1, sheet.rowCount)?.find(row => row.getCell(1).value === "North Total");
      expect(northRow?.getCell(3).value).toBe(subtotal);
      expect(sheet.lastRow?.getCell(1).value).toBe("Grand Total");
      expect(sheet.lastRow?.getCell(3).value).toBe(total);
    }
  });

  it("abandons a pending export when the selected persona changes", async () => {
    let deliver!: (value: ExecuteResponse) => void;
    vi.mocked(queryRouterApiClient.execute).mockResolvedValueOnce(result).mockReturnValueOnce(
      new Promise(resolve => { deliver = resolve; }),
    );
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(2));
    const signal = vi.mocked(queryRouterApiClient.execute).mock.calls[1][2];
    await selectNarrowPersona();
    expect(signal?.aborted).toBe(true);
    await act(async () => deliver(result));
    expect(downloadText).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
  });

  it("removes the previous result/export on persona switch without a new Run", async () => {
    vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
    expect(vi.mocked(downloadText).mock.calls[0][2]).toContain("restricted marker");
    await selectNarrowPersona();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Export" })).toBeNull());
    expect(useBuilderStore.getState().pivotState.executeResult).toBeNull();
    expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(2);
  });

  it("does not install a late response from the previous persona", async () => {
    let deliver!: (value: ExecuteResponse) => void;
    vi.mocked(queryRouterApiClient.execute).mockReturnValue(new Promise((resolve) => { deliver = resolve; }));
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(1));
    const signal = vi.mocked(queryRouterApiClient.execute).mock.calls[0][2];
    await selectNarrowPersona();
    expect(signal?.aborted).toBe(true);
    await act(async () => deliver(result));
    expect(screen.queryByRole("button", { name: "Export" })).toBeNull();
    expect(useBuilderStore.getState().pivotState.executeResult).toBeNull();
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });

  it("preserves a valid narrow-persona result across panel navigation", async () => {
    const narrowResult = { ...result,
      rows: [{ region: "permitted marker", amount__sum__0: 3 }],
    } as unknown as ExecuteResponse;
    vi.mocked(queryRouterApiClient.execute).mockResolvedValue(narrowResult);
    const first = mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    await selectNarrowPersona();
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("button", { name: "Export" });
    expect(vi.mocked(queryRouterApiClient.execute).mock.calls[0][1]).toBe("narrow");
    first.unmount();
    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run" })).toBeEnabled());
    // Navigation itself preserves the answer without replay. Creating a new
    // artifact must nevertheless obtain a current governed answer.
    expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(1);
    fireEvent.click(await screen.findByRole("button", { name: "Export" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(downloadText).toHaveBeenCalledTimes(1));
    expect(vi.mocked(downloadText).mock.calls[0][2]).toContain("permitted marker");
    expect(vi.mocked(downloadText).mock.calls[0][2]).not.toContain("restricted marker");
    expect(useBuilderStore.getState().workingSelections[workingModelKey("project", "model")].personaId).toBe("narrow");
    expect(queryRouterApiClient.execute).toHaveBeenCalledTimes(2);
  });
});

it("does not fall back to details after a deployment conflict on options", async () => {
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);
  vi.mocked(queryRouterApiClient.drillThrough).mockReset();
  vi.mocked(queryRouterApiClient.drillOptions).mockRejectedValueOnce({
    response: {status: 409, data: {detail: "Deployed model changed; reload its field surface"}},
  });
  mount();
  await runPivot();
  fireEvent.click((await screen.findAllByTitle(/Drill-through: Amount/i))[0]);
  await screen.findByText(/model changed/i);
  expect(queryRouterApiClient.drillThrough).not.toHaveBeenCalled();
});

it.each(["deployment", "persona", "entitlement"])("refuses to export pivot detail after a change of %s", async change => {
  vi.mocked(queryRouterApiClient.execute).mockResolvedValue(result);
  vi.mocked(queryRouterApiClient.drillOptions).mockResolvedValue({ hierarchies: [] });
  const read = vi.mocked(queryRouterApiClient.drillThrough).mockReset();
  const displayed: DrillThroughResponse = {
    model_id: "model", project_id: "project", persona_id: "west",
    columns: ["region"], rows: [{region: "North"}], page: {cursor: "", has_more: false},
    drill_mode: "leaf", drill_dimension: null, hierarchy_path: [], drillable_hierarchies: [],
    route_type: "source", execution_ms: 1, bytes_processed: 0, rows_returned: 1, cache_status: "cache_hit",
    freshness: {is_live: true, is_stale: false, last_refreshed_at: null},
  };
  read.mockResolvedValueOnce(displayed);
  if (change === "persona") read.mockResolvedValueOnce({...displayed, persona_id: "east", rows: [{region: "East"}]});
  else read.mockRejectedValueOnce({response: {status: change === "deployment" ? 409 : 403, data: {detail: "Deployed model changed; reload its field surface"}}});
  mount();
  await runPivot();
  fireEvent.click((await screen.findAllByTitle(/Drill-through: Amount/i))[0]);
  await screen.findByText("Cached result");
  fireEvent.click(screen.getByRole("button", {name: /export all detail/i}));
  await screen.findByText(change === "deployment" ? /model changed/i : /drill access changed/i);
  expect(screen.queryByText("Cached result")).toBeNull();
  expect(read.mock.calls.map(([, request]) => request.expected_deployed_version_id)).toEqual(["v1", "v1"]);
  expect(downloadText).not.toHaveBeenCalled();
});
