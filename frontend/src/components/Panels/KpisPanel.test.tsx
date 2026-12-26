import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, renderHook, screen, waitFor, within, act, cleanup } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";
import { CanvasHistoryContext, useHistoryVisit } from "../Builder/useHistoryVisit";
import { useCanvasHistory } from "../Builder/useCanvasHistory";

const listKpisMock = vi.fn();
const createKpiMock = vi.fn();
const updateKpiMock = vi.fn();
const deleteKpiWithHistoryMock = vi.fn();
const evaluateKpiMock = vi.fn();
// The panel evaluates its cards through the batch route; each requested id is
// answered by evaluateKpiMock so a test states one result per KPI.
const evaluateBatchMock = vi.fn(async (
  projectId: string, modelId: string, data: { kpi_ids: string[] },
  _personaId?: string, scope?: unknown, deployedOnly?: boolean,
) => ({
  results: await Promise.all(data.kpi_ids.map((id) =>
    evaluateKpiMock(projectId, modelId, id, deployedOnly, ...(scope ? [scope] : [])))),
}));
const listMeasuresMock = vi.fn();
const listDimensionsMock = vi.fn();
const getModelMock = vi.fn();
const versionsMock = vi.fn();
const revertMock = vi.fn();
const certifyMock = vi.fn();
const deprecateMock = vi.fn();
const deployMock = vi.fn();
const validateExpressionMock = vi.fn();
const evaluateAdhocMock = vi.fn();

vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {get: (...args: unknown[]) => getModelMock(...args)},
  personasApi: {list: vi.fn().mockResolvedValue([])},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales"}, {id: "cost"}])},
  fieldCompatibilityApi: {get: vi.fn().mockResolvedValue({field_surface: {model_id: "model-1", deployed_version_id: "v1", fact_group_id: "sales", measures: ["m1"], dimensions: [], hierarchies: [], columns: [], user_defined_attributes: []}})},
  kpisApi: {
    list: (...args: unknown[]) => listKpisMock(...args),
    create: (...args: unknown[]) => createKpiMock(...args),
    update: (...args: unknown[]) => updateKpiMock(...args),
    deleteWithHistory: (...args: unknown[]) => deleteKpiWithHistoryMock(...args),
    evaluate: (...args: unknown[]) => evaluateKpiMock(...args),
    evaluateBatch: (...args: Parameters<typeof evaluateBatchMock>) => evaluateBatchMock(...args),
    versions: (...args: unknown[]) => versionsMock(...args),
    revert: (...args: unknown[]) => revertMock(...args),
    certify: (...args: unknown[]) => certifyMock(...args),
    deprecate: (...args: unknown[]) => deprecateMock(...args),
    deploy: (...args: unknown[]) => deployMock(...args),
    validateExpression: (...args: unknown[]) => validateExpressionMock(...args),
    evaluateAdhoc: (...args: unknown[]) => evaluateAdhocMock(...args),
    listUsage: vi.fn().mockResolvedValue([]),
    reportUsage: vi.fn().mockResolvedValue({}),
  },
  measuresApi: {
    list: (...args: unknown[]) => listMeasuresMock(...args),
  },
  dimensionsApi: {
    list: (...args: unknown[]) => listDimensionsMock(...args),
  },
  preferencesApi: {
    get: vi.fn().mockResolvedValue({ favourites: { kpi: [], named_set: [] }, recently_used: { kpi: [], named_set: [] } }),
    toggleFavourite: vi.fn().mockResolvedValue({ favourited: true }),
    recordRecentlyUsed: vi.fn().mockResolvedValue({ recorded: true }),
  },
}));

// Bug-5486: KpiPreviewCard (rendered on wizard steps 0-3 once an expression
// exists) debounces a live evaluate-adhoc call behind a real 600ms setTimeout.
// That real timer fires at an unpredictable point relative to this suite's
// multi-step userEvent walks, and its async settle runs an un-acted setState
// that, under full-suite CPU contention, intermittently lands inside one of
// the tests' `waitFor` polls and breaks it (the full-suite-only timeout flake).
// The preview is incidental here — no test in this file asserts its output, so
// we stub it to a no-op. This removes the async leak at its source while every
// behavioural assertion (wizard build, payload shape, submit) is preserved.
vi.mock("../KpiWizard/KpiPreviewCard", () => ({
  __esModule: true,
  default: () => null,
}));

import { useBuilderStore } from "../../store/builderStore";
import KpisPanel from "./KpisPanel";

const DEPLOYED_MODEL = { id: "model-1", deployed_version_id: "v1" };

const SAMPLE_MEASURES = [
  { id: "m1", name: "Revenue", display_name: "Revenue", expression: "SUM(revenue)" },
  { id: "m2", name: "Target", display_name: "Target", expression: "SUM(target)" },
];

const SAMPLE_KPIS = [
  {
    id: "k1",
    name: "revenue_target",
    display_name: "Revenue Target",
    description: "Tracks revenue vs target",
    display_folder: "Financial",
    value_measure_id: null,
    goal_measure_id: null,
    status_expression: null,
    expression: 'safe_div(measure("Revenue"), measure("Target"))',
    kpi_type: "ratio",
    status_graphic: "Traffic Light",
    trend_graphic: "Standard Arrow",
    weight: 1.0,
    parent_kpi_id: null,
    certification_status: "certified",
    owner_user_id: null,
    created_at: "2026-01-01",
    updated_at: "2026-01-01",
  },
];

const NULL_EVAL = {
  kpi_id: null,
  value: null,
  target: null,
  goal: null,
  status: null,
  status_label: null,
  status_color: null,
  trend: null,
  trend_label: null,
  trend_pct: null,
  formatted_value: null,
  formatted_target: null,
  formatted_goal: null,
  formatted_variance: null,
  trend_series: null,
  evaluation_ms: null,
};

const VALID_RESPONSE = {
  valid: true,
  errors: [],
  warnings: [],
  referenced_measures: [],
  referenced_kpis: [],
  referenced_dimensions: [],
  has_time_intelligence: false,
  requires_time_dimension: false,
  detected_agg_mode: null,
  expression_tree: null,
  compiled_sql_preview: null,
};

function renderPanel(retry: boolean | number = false) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry } },
  });
  const view = render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
          <Routes>
            <Route path="/p/:projectId/m/:modelId" element={<KpisPanel />} />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
  return { ...view, qc };
}

type User = ReturnType<typeof userEvent.setup>;

async function pickOption(user: User, comboName: RegExp, optionName: RegExp | string) {
  // MUI Select renders a div[role="combobox"] inside a FormControl.
  // The accessible name may not always match getByRole("combobox"),
  // so we try getByRole first, falling back to getByLabelText.
  let trigger: HTMLElement;
  try {
    trigger = screen.getByRole("combobox", { name: comboName });
  } catch {
    trigger = screen.getByLabelText(comboName);
  }
  await user.click(trigger);
  const listbox = await screen.findByRole("listbox");
  const optionRegex = typeof optionName === "string" ? new RegExp(optionName) : optionName;
  await user.click(within(listbox).getByRole("option", { name: optionRegex }));
}

async function clickNext(user: User) {
  await user.click(screen.getByRole("button", { name: "Next" }));
}

describe("KpisPanel", () => {
  // Bug-5510: MUI Dialog/Select transitions and any residual debounce timers
  // (KpiPreviewCard is stubbed but MUI internal setTimeout calls remain) fire
  // at unpredictable times under full-suite CPU contention and cause waitFor
  // assertions to race with intermediate states. Fake timers give deterministic
  // control: userEvent advances them during interactions, and afterEach flushes
  // remaining timers before React cleanup to prevent setState-after-unmount.
  beforeEach(() => {
    useBuilderStore.getState().reset();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    listKpisMock.mockReset();
    createKpiMock.mockReset();
    updateKpiMock.mockReset();
    deleteKpiWithHistoryMock.mockReset();
    evaluateKpiMock.mockReset();
    getModelMock.mockReset().mockResolvedValue(DEPLOYED_MODEL);
    evaluateBatchMock.mockClear();
    listMeasuresMock.mockReset();
    listDimensionsMock.mockReset().mockResolvedValue([]);
    versionsMock.mockReset();
    revertMock.mockReset();
    certifyMock.mockReset();
    deprecateMock.mockReset();
    validateExpressionMock.mockReset().mockResolvedValue(VALID_RESPONSE);
    evaluateAdhocMock.mockReset().mockRejectedValue(new Error("not implemented"));
  });

  afterEach(() => {
    // Flush all pending timers (MUI transitions, debounces) so their setState
    // calls resolve while the component tree is still mounted.
    act(() => { vi.runOnlyPendingTimers(); });
    cleanup();
    vi.useRealTimers();
  });

  it("renders heading", async () => {
    listKpisMock.mockResolvedValue([]);
    listMeasuresMock.mockResolvedValue([]);
    renderPanel();
    expect(screen.getByText("KPIs")).toBeTruthy();
  });

  it("shows empty state when no KPIs", async () => {
    listKpisMock.mockResolvedValue([]);
    listMeasuresMock.mockResolvedValue([]);
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText(/No KPIs defined/)).toBeTruthy();
    });
  });

  it("evaluates the current cards together and refreshes a dependent value after deletion", async () => {
    const margin = { ...SAMPLE_KPIS[0], id: "k2", name: "margin", display_name: "Margin" };
    let rows = [SAMPLE_KPIS[0], margin];
    listKpisMock.mockImplementation(async () => rows);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockImplementation(async (_p: string, _m: string, id: string) => ({
      ...NULL_EVAL,
      kpi_id: id,
      formatted_value: rows.length === 1 ? "updated value" : `${id} value`,
    }));
    deleteKpiWithHistoryMock.mockImplementation(async () => {
      rows = [SAMPLE_KPIS[0]];
      return null;
    });
    renderPanel();

    expect((await screen.findByText("k1 value")).parentElement).toHaveTextContent("Value: k1 value");
    expect(screen.getByText("k2 value").parentElement).toHaveTextContent("Value: k2 value");
    expect(evaluateBatchMock.mock.calls).toEqual([
      ["proj-1", "model-1", { kpi_ids: ["k1", "k2"] }, undefined, undefined, false],
    ]);

    const user = userEvent.setup({advanceTimers: vi.advanceTimersByTime});
    const card = screen.getByText("Margin").closest(".MuiCard-root") as HTMLElement;
    await user.click(within(card).getByRole("button", {name: "Delete"}));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", {name: "Delete"}));
    expect((await screen.findByText("updated value")).parentElement).toHaveTextContent("Value: updated value");
    expect(screen.queryByText("Margin")).not.toBeInTheDocument();
    expect(evaluateBatchMock.mock.calls).toHaveLength(2);
    expect(evaluateBatchMock.mock.lastCall).toEqual(
      ["proj-1", "model-1", { kpi_ids: ["k1"] }, undefined, undefined, false],
    );
  });

  it("shows KPI cards with certification badge", async () => {
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue({
      value: 100, goal: 80, status: 1, trend: 1,
      status_label: "In Target", trend_label: "Improving",
      formatted_value: "100.00", formatted_goal: "80.00",
    });
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText("Revenue Target")).toBeTruthy();
    });
    expect(screen.getByText("certified")).toBeTruthy();
    expect(screen.getByText("Traffic Light")).toBeTruthy();
  });

  it("shows evaluation data on an undeployed model and refreshes after deployment", async () => {
    getModelMock.mockResolvedValue({ ...DEPLOYED_MODEL, deployed_version_id: null });
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    const result = {
      value: 100, goal: 80, status: 1, trend: 1,
      status_label: "In Target", trend_label: "Improving",
      formatted_value: "100.00", formatted_goal: "80.00",
    };
    evaluateKpiMock.mockResolvedValue(result);
    const { qc } = renderPanel();
    await waitFor(() => {
      expect(screen.getByText("100.00").parentElement).toHaveTextContent("Value: 100.00");
      expect(screen.getByText("80.00").parentElement).toHaveTextContent("Goal: 80.00");
      expect(screen.getByText("In Target")).toBeTruthy();
      expect(screen.getByText("Improving")).toBeTruthy();
    });
    expect(evaluateKpiMock).toHaveBeenCalledTimes(1);
    expect(evaluateKpiMock).toHaveBeenLastCalledWith("proj-1", "model-1", "k1", false);

    getModelMock.mockResolvedValue(DEPLOYED_MODEL);
    evaluateKpiMock.mockResolvedValue({ ...result, value: 120, formatted_value: "120.00" });
    await act(async () => { await qc.invalidateQueries({ queryKey: ["models", "proj-1", "model-1"] }); });
    expect((await screen.findByText("120.00")).parentElement).toHaveTextContent("Value: 120.00");
    expect(screen.getByText("120.00")).toBeVisible();
    expect(evaluateKpiMock).toHaveBeenCalledTimes(2);
  });

  it("waits for late deployment metadata and retries a failed evaluation only on request", async () => {
    let resolveModel!: (model: typeof DEPLOYED_MODEL) => void;
    getModelMock.mockReturnValue(new Promise<typeof DEPLOYED_MODEL>((resolve) => { resolveModel = resolve; }));
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockRejectedValue({ response: { data: { detail: "Measure Target is not available" } } });
    renderPanel(1);
    expect(await screen.findByText("Revenue Target")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Publish" })).not.toBeInTheDocument();
    expect(evaluateKpiMock).not.toHaveBeenCalled();

    await act(async () => { resolveModel(DEPLOYED_MODEL); });
    expect(await screen.findByRole("button", { name: "Publish" })).toBeVisible();
    expect(await screen.findByText("Measure Target is not available")).toBeVisible();
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(evaluateKpiMock).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Measure Target is not available")).toBeVisible();

    evaluateKpiMock.mockResolvedValue({ value: 100, status: 1, formatted_value: "100.00" });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect((await screen.findByText("100.00")).parentElement).toHaveTextContent("Value: 100.00");
    expect(screen.getByText("100.00")).toBeVisible();
    expect(evaluateKpiMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Measure Target is not available")).toBeNull();
  });

  it("hides the trend chip when trend is null (Insufficient Data)", async () => {
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue({
      value: 100, goal: 80, status: 1, trend: null,
      status_label: "In Target", trend_label: "Insufficient Data",
      status_color: "#388E3C",
      formatted_value: "100.00", formatted_goal: "80.00",
    });
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText("In Target")).toBeTruthy();
    });
    // Newly-created KPIs have no snapshot history; the trend is genuinely
    // unknown, so the chip must be suppressed (consistent with KpiCard).
    expect(screen.queryByText("Insufficient Data")).toBeNull();
  });

  it("resolves the status chip from the authoritative numeric status (F-017-17)", async () => {
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    // F-017-17 / F-017-02: the backend now derives status from the matched band
    // (absolute_value via colour), so an "Off Target" red band reports status
    // -1 — the int and the label agree. The chip must trust that numeric status
    // (a failure icon), NOT keyword-match the English label (which broke for
    // custom and non-English labels).
    evaluateKpiMock.mockResolvedValue({
      value: 0.84, goal: null, status: -1, trend: null,
      status_label: "Off Target", trend_label: null,
      status_color: "#D32F2F",
      formatted_value: "0.84",
    });
    renderPanel();
    const chip = (await screen.findByText("Off Target")).closest(
      ".MuiChip-root",
    ) as HTMLElement;
    expect(chip).toBeTruthy();
    // status -1 -> bad -> ErrorIcon.
    expect(within(chip).getByTestId("ErrorIcon")).toBeTruthy();
    expect(within(chip).queryByTestId("CheckCircleIcon")).toBeNull();
  });

  it("shows the target failure alongside the scored band", async () => {
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue({
      value: 1.2, goal: null, status: 1, trend: null,
      status_label: "Above Target", trend_label: null,
      status_color: "#388E3C",
      formatted_value: "1.2",
      evaluation_failed: true,
      evaluation_failure_reason: "Target query failed",
    });
    renderPanel();
    const chip = (await screen.findByText("Above Target")).closest(
      ".MuiChip-root",
    ) as HTMLElement;
    expect(chip).toBeTruthy();
    expect(within(chip).getByTestId("CheckCircleIcon")).toBeTruthy();
    expect(within(chip).queryByTestId("ErrorIcon")).toBeNull();
    expect(screen.getByText("Target query failed")).toBeVisible();
  });

  it("shows deprecated warning banner on deprecated KPI card", async () => {
    listKpisMock.mockResolvedValue([{ ...SAMPLE_KPIS[0], certification_status: "deprecated" }]);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue(NULL_EVAL);
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText(/This KPI is deprecated/)).toBeTruthy();
    });
  });

  it("Add KPI opens the business builder dialog", async () => {
    listKpisMock.mockResolvedValue([]);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add KPI" }));
    await waitFor(() => expect(screen.getByRole("dialog")).toBeTruthy());
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "Create KPI" })).toBeTruthy();
  });

  it("Advanced KPI opens the v2 wizard on the Type step", async () => {
    listKpisMock.mockResolvedValue([]);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Advanced KPI" }));
    await screen.findByRole("heading", { name: "What kind of KPI?" });
    // Cannot advance until type is chosen.
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });

  it("builds a KPI through the v2 wizard and submits", async () => {
    listKpisMock.mockResolvedValue([]);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    createKpiMock.mockResolvedValue({ id: "new" });
    renderPanel();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Advanced KPI" }));
    await screen.findByRole("heading", { name: "What kind of KPI?" });

    // Step 1: pick type and measure using MUI Select (div[role=combobox])
    const comboboxes = screen.getAllByRole("combobox");
    // First combobox is the KPI type selector
    await user.click(comboboxes[0]);
    const typeListbox = await screen.findByRole("listbox");
    await user.click(within(typeListbox).getByText(/Simple measure/));

    // Now a value measure dropdown should appear
    await waitFor(() => expect(screen.getAllByRole("combobox").length).toBeGreaterThan(1));
    const updatedComboboxes = screen.getAllByRole("combobox");
    // The new combobox is the value measure selector
    await user.click(updatedComboboxes[updatedComboboxes.length - 1]);
    const measureListbox = await screen.findByRole("listbox");
    await user.click(within(measureListbox).getByText("Revenue"));

    await waitFor(() => expect(screen.getByRole("button", { name: "Next" })).toBeEnabled());
    await clickNext(user); // -> Target & direction

    // Step 2: leave defaults (no target, higher is better)
    await clickNext(user); // -> Thresholds

    // Step 3: leave defaults
    await clickNext(user); // -> Name & format

    // Step 4: fill in display name
    const nameField = await screen.findByLabelText(/Display name/i);
    await user.type(nameField, "My KPI");

    await clickNext(user); // -> Review

    // Wait for validation to complete
    await waitFor(() => expect(validateExpressionMock).toHaveBeenCalled());

    // Submit
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createKpiMock).toHaveBeenCalled());

    const payload = createKpiMock.mock.calls[0][2] as Record<string, unknown>;
    expect(payload.kpi_type).toBe("simple_measure");
    expect(payload.name).toBe("my_kpi");
    expect(payload.expression).toBe('measure("Revenue")');
  });

  it("edit opens v2 wizard with pre-filled form", async () => {
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue(NULL_EVAL);
    versionsMock.mockResolvedValue([]);
    renderPanel();
    const user = userEvent.setup();

    await waitFor(() => expect(screen.getByText("Revenue Target")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Edit" }));

    // V2 wizard opens with the type step
    await screen.findByRole("heading", { name: "What kind of KPI?" });
  });

  it.each([
    ["a guided KPI with a saved expression", {
      business_definition: { formula: { type: "ratio", numerator_measure_id: "m1", denominator_measure_id: "m2" } },
    }],
    // Bug-14202: a composite is valued from its children and has no expression.
    ["a composite valued from its children", { kpi_type: "composite", expression: null }],
  ])("lets a modeller publish an uncertified KPI: %s", async (_case, fields) => {
    let isDeployed = false;
    const kpi = { ...SAMPLE_KPIS[0], certification_status: "draft", ...fields };
    listKpisMock.mockImplementation(async () => [{ ...kpi, is_deployed: isDeployed }]);
    deployMock.mockReset().mockImplementation(async () => { isDeployed = true; });
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue(NULL_EVAL);
    useBuilderStore.getState().setReadOnly(true);
    renderPanel();

    expect(await screen.findByText("Revenue Target")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Publish" })).toBeNull();
    act(() => useBuilderStore.getState().setReadOnly(false));
    await userEvent.click(await screen.findByRole("button", { name: "Publish" }));
    expect(await screen.findByRole("button", { name: "Unpublish" })).toBeInTheDocument();
    expect(deployMock).toHaveBeenCalledWith("proj-1", "model-1", "k1");
  });

  it.each([true, false])("offers undo after a confirmed delete only with verified history (%s)", async (verified) => {
    listKpisMock.mockResolvedValue(SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue(NULL_EVAL);
    const definition = {
      name: SAMPLE_KPIS[0].name,
      kpi_type: "composite",
      composition_recovery: { child_ids: ["a", "b"], signature: "proof" },
      business_definition: { target: { type: "measure", measure_id: "m1" } },
    };
    deleteKpiWithHistoryMock.mockResolvedValue(verified ? definition : null);
    createKpiMock.mockResolvedValue({ id: "recreated" });
    const { qc } = renderPanel();
    const { result } = renderHook(() => useCanvasHistory([], vi.fn(), "proj-1", "model-1", qc),
      { wrapper: function Builder({ children }) {
        const visit = useHistoryVisit("proj-1", "model-1", false);
        return <ConfirmProvider><CanvasHistoryContext.Provider value={visit}>
          {children}
        </CanvasHistoryContext.Provider></ConfirmProvider>;
      } });
    const user = userEvent.setup();

    await waitFor(() => expect(screen.getByText("Revenue Target")).toBeTruthy());
    await user.click(screen.getByRole("button", { name: "Delete" }));
    // Confirm dialog
    const confirmBtn = await screen.findByRole("button", { name: /delete/i });
    await user.click(confirmBtn);
    if (!verified) {
      await waitFor(() => expect(useBuilderStore.getState().globalMessage).toMatchObject({
        text: expect.stringMatching(/undo is unavailable/i),
        severity: "warning",
      }));
      expect(result.current.canUndo).toBe(false);
      return;
    }
    await waitFor(() => expect(result.current.canUndo).toBe(true));
    expect(deleteKpiWithHistoryMock).toHaveBeenCalledWith("proj-1", "model-1", "k1");
    await act(async () => { await result.current.undo(); });
    expect(createKpiMock).toHaveBeenCalledWith("proj-1", "model-1", definition, expect.any(Function));
    await act(async () => { await result.current.redo(); });
    expect(deleteKpiWithHistoryMock).toHaveBeenLastCalledWith("proj-1", "model-1", "recreated", ["a", "b"]);
  });
  it("uses the scoped KPI owner and rejects stale results and an old delete confirmation", async () => {
    const pending: ((value: unknown) => void)[] = [];
    evaluateKpiMock.mockImplementation(() => new Promise(resolve => pending.push(resolve)));
    listKpisMock.mockImplementation(async (_p, _m, _persona, _deployed, scope) => scope?.factGroupId === "cost" ? [] : SAMPLE_KPIS);
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    const card = screen.getByText("Revenue Target").closest(".MuiCard-root") as HTMLElement;
    await waitFor(() => expect(evaluateKpiMock).toHaveBeenCalledWith("proj-1", "model-1", "k1", false,
      expect.objectContaining({factGroupId: "sales", deployedVersionId: "v1", principalKey: expect.any(String)})));
    const user = userEvent.setup({advanceTimers: vi.advanceTimersByTime});
    await user.click(within(card).getByRole("button", {name: "Delete"}));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "cost"}));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", {name: "Delete"}));
    await act(async () => { for (const resolve of pending) resolve({...NULL_EVAL, value: 987654, formatted_value: "OLD VALUE"}); });
    expect(deleteKpiWithHistoryMock).not.toHaveBeenCalled();
    expect(screen.queryByText("OLD VALUE")).not.toBeInTheDocument();
    await waitFor(() => expect(card).toHaveAttribute("aria-disabled", "true"));
    expect(evaluateKpiMock.mock.calls.some(args => args[4]?.factGroupId === "cost")).toBe(false);
  });

});

describe("KPI list loading", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    getModelMock.mockReset().mockResolvedValue(DEPLOYED_MODEL);
    listKpisMock.mockReset();
    listMeasuresMock.mockResolvedValue(SAMPLE_MEASURES);
    evaluateKpiMock.mockResolvedValue(NULL_EVAL);
    listDimensionsMock.mockResolvedValue([]);
  });
  afterEach(() => {
    cleanup();
  });
  it("shows load failure and recovers through Retry", async () => {
    listKpisMock.mockRejectedValueOnce(new Error("list unavailable")).mockResolvedValue([]);
    renderPanel();
    expect(await screen.findByText("list unavailable")).toBeInTheDocument();
    expect(screen.queryByText("No KPIs defined yet.")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No KPIs defined yet.")).toBeInTheDocument();
    expect(listKpisMock).toHaveBeenCalledTimes(2);
  });
  it("retains KPIs when refetch fails", async () => {
    listKpisMock.mockResolvedValueOnce(SAMPLE_KPIS).mockRejectedValue(new Error("refresh unavailable"));
    const { qc } = renderPanel();
    await screen.findByText("Revenue Target");
    await act(() => qc.invalidateQueries({ queryKey: ["kpis"] }));
    expect(await screen.findByText("refresh unavailable")).toBeInTheDocument();
    expect(screen.getByText("Revenue Target")).toBeInTheDocument();
    expect(screen.queryByText("No KPIs defined yet.")).not.toBeInTheDocument();
  });
});
