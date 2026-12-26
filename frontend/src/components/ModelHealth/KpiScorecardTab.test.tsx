import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useBuilderStore } from "../../store/builderStore";
import KpiScorecardTab from "./KpiScorecardTab";
import { factGroupsApi, personasApi } from "../../api/client";
import type { Kpi, KpiBatchResponse } from "../../api/types";

const useKpisMock = vi.fn();
const useKpiBatchEvaluationMock = vi.fn();

vi.mock("../../api/client", async (original) => ({
  ...(await original<typeof import("../../api/client")>()),
  authApi: { me: vi.fn().mockResolvedValue({ id: "reader" }) },
  modelsApi: { get: vi.fn().mockResolvedValue({ deployed_version_id: "v1" }) },
  factGroupsApi: { list: vi.fn().mockResolvedValue([]) },
  personasApi: { list: vi.fn().mockResolvedValue([{ id: "technical", automatic_selection_allowed: true }]) },
}));
vi.mock("../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../api/hooks")>()),
  useKpis: (...args: unknown[]) => useKpisMock(...args),
  useKpiBatchEvaluation: (...args: unknown[]) => useKpiBatchEvaluationMock(...args),
  // F-017-25: the scorecard now reads personas for the "view as persona"
  // switcher. Default to an empty list so the switcher is simply hidden.
  usePersonas: () => ({ data: [], isLoading: false }),
}));

vi.mock("../../i18n", () => ({
  useT: () => (key: string) => key,
}));

vi.mock("../HelpIconButton", () => ({
  default: () => null,
}));

function makeKpi(id: string, name: string, overrides: Partial<Kpi> = {}): Kpi {
  return {
    id,
    name,
    display_name: name,
    description: `Description of ${name}`,
    certification_status: null,
    display_folder: null,
    ...overrides,
  } as Kpi;
}

function makeBatchResponse(kpis: Kpi[]): KpiBatchResponse {
  return {
    results: kpis.map((k) => ({
      kpi_id: k.id,
      value: 100,
      target: 80,
      status: 1,
      status_label: "Good",
      status_color: "#2e7d32",
      trend: 1,
      trend_label: "Improving",
      trend_pct: 5.0,
      formatted_value: "100",
      formatted_target: "80",
      formatted_variance: "+20",
      trend_series: [
        { period: "Q1", value: 90 },
        { period: "Q2", value: 100 },
      ],
      evaluation_ms: 10,
      goal: null,
      formatted_goal: null,
    })),
    evaluation_ms: 50,
  };
}

function renderTab() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <KpiScorecardTab projectId="proj-1" modelId="model-1" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  useBuilderStore.getState().reset();
  vi.mocked(factGroupsApi.list).mockReset().mockResolvedValue([{id: "sales", name: "Sales"}, {id: "cost", name: "Cost"}] as never);
  vi.mocked(personasApi.list).mockReset().mockResolvedValue([{ id: "technical", automatic_selection_allowed: true }] as never);
  useKpisMock.mockReset();
  useKpiBatchEvaluationMock.mockReset();
});

describe("KpiScorecardTab", () => {
  it("keeps the scorecard blocked when the audience-aware resolver refuses Automatic", async () => {
    vi.mocked(factGroupsApi.list).mockResolvedValue([{ id: "sales", name: "Sales" }] as never);
    vi.mocked(personasApi.list).mockImplementation(async (_p, _m, options) => (
      options?.forAudience
        ? [{ id: "technical", automatic_selection_allowed: false }]
        : [{ id: "technical", automatic_selection_allowed: false }, { id: "authoring-only", automatic_selection_allowed: false }]
    ) as never);
    useKpisMock.mockReturnValue({ data: [], isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({ data: undefined, isLoading: false });

    renderTab();
    await waitFor(() => expect(screen.getByText("persona.scopeNotReady")).toBeInTheDocument());
    expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toBeNull();
  });

  it("shows loading spinner while KPIs load", async () => {
    useKpisMock.mockReturnValue({ data: undefined, isLoading: true });
    useKpiBatchEvaluationMock.mockReturnValue({ data: undefined, isLoading: false });

    const { container } = renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(container.querySelector("[role='progressbar']")).toBeTruthy();
    // Redesign D6: the KPI tab has no picker of its own; the header's
    // View as picker owns the shared selection.
    expect(screen.queryByRole("combobox", {name: "persona.factGroupLabel"})).toBeNull();
  });

  it("shows empty state when no KPIs exist", async () => {
    useKpisMock.mockReturnValue({ data: [], isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({ data: undefined, isLoading: false });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(screen.getByText("kpiScorecard.noKpisTitle")).toBeTruthy();
    expect(screen.queryByRole("combobox", {name: "persona.factGroupLabel"})).toBeNull();
    expect(screen.getByText("kpiScorecard.noKpisDescription")).toBeTruthy();
  });

  // Bug-9585 (round-3 external review): a failed request must not collapse
  // into the "no KPIs" empty state — that misrepresents an outage as a
  // legitimate finding. Mirrors NamedSetsScorecardTab's identical fix.
  it("shows a retryable error, not the empty state, when the request fails", async () => {
    const refetch = vi.fn();
    useKpisMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      refetch,
    });
    useKpiBatchEvaluationMock.mockReturnValue({ data: undefined, isLoading: false });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(screen.getByText("kpiScorecard.loadError")).toBeTruthy();
    expect(screen.queryByText("kpiScorecard.noKpisTitle")).toBeNull();

    screen.getByText("common.retry").click();
    expect(refetch).toHaveBeenCalled();
  });

  it("shows a failed evaluation on the scorecard and on every card, not as missing data", async () => {
    const refetch = vi.fn();
    const kpis = [makeKpi("k1", "Revenue"), makeKpi("k2", "Profit")];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({ data: undefined, isLoading: false, error: {}, refetch });

    renderTab();
    await waitFor(() => expect(screen.getByTestId("kpi-scorecard-evaluation-error")).toBeInTheDocument());
    expect(screen.getAllByText("kpiScorecard.evaluationLoadError")).toHaveLength(1 + kpis.length);
    expect(screen.queryByText("kpiScorecard.noDataAvailable")).toBeNull();
    // Status counts would report every KPI as unknown; they are withheld.
    expect(screen.queryByText(/kpiScorecard.statusGood/)).toBeNull();

    await userEvent.click(within(screen.getByTestId("kpi-scorecard-evaluation-error")).getByText("common.retry"));
    expect(refetch).toHaveBeenCalled();
  });

  it("filters by the indicator types the server stores", async () => {
    const kpis = [
      makeKpi("k1", "Revenue", { indicator_type: "gauge" }),
      makeKpi("k2", "Profit", { indicator_type: "none" }),
    ];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({ data: makeBatchResponse(kpis), isLoading: false });

    renderTab();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("combobox", { name: "kpiScorecard.indicatorLabel" }));
    expect(within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "kpiScorecard.indicatorAll", "kpis.wizard.v2.indicatorNone", "kpis.wizard.v2.indicatorTrafficLight",
      "kpis.wizard.v2.indicatorGauge", "kpis.wizard.v2.indicatorScorecard",
    ]);
    await user.click(screen.getByRole("option", { name: "kpis.wizard.v2.indicatorGauge" }));
    expect(screen.getByText("Revenue")).toBeTruthy();
    expect(screen.queryByText("Profit")).toBeNull();
  });

  it("renders KPI cards with batch evaluation data", async () => {
    const kpis = [
      makeKpi("k1", "Revenue"),
      makeKpi("k2", "Profit"),
    ];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({
      data: makeBatchResponse(kpis),
      isLoading: false,
    });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(screen.getByText("Revenue")).toBeTruthy();
    expect(screen.getByText("Profit")).toBeTruthy();
  });

  it("renders summary bar with status counts", async () => {
    const kpis = [
      makeKpi("k1", "Revenue"),
      makeKpi("k2", "Margin"),
      makeKpi("k3", "Load"),
    ];
    const batch = makeBatchResponse(kpis);
    Object.assign(batch.results[2], {
      status: null, status_label: "Poor weather", status_color: "#7b1fa2", status_position: 80,
    });
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({ data: batch, isLoading: false });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    // Two KPIs have status=1 (Good); the third matched a band without a status.
    expect(screen.getByText(/2 kpiScorecard\.statusGood/)).toBeTruthy();
    expect(screen.getByText("0 kpiScorecard.statusPoor")).toBeTruthy();
    expect(screen.getByText("1 kpiScorecard.statusNone")).toBeTruthy();
    expect(screen.queryByText(/kpiScorecard\.statusUnknown/)).toBeNull();
  });

  it("groups KPIs by display_folder", async () => {
    const kpis = [
      makeKpi("k1", "Revenue", { display_folder: "Financial" }),
      makeKpi("k2", "CAC", { display_folder: "Marketing" }),
      makeKpi("k3", "Profit", { display_folder: "Financial" }),
    ];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({
      data: makeBatchResponse(kpis),
      isLoading: false,
    });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(screen.getAllByText(/Financial/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Marketing/).length).toBeGreaterThan(0);
  });

  it("passes all KPI IDs to batch evaluation hook", async () => {
    const kpis = [
      makeKpi("k1", "Revenue"),
      makeKpi("k2", "Profit"),
      makeKpi("k3", "Growth"),
    ];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({
      data: makeBatchResponse(kpis),
      isLoading: false,
    });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    // F-017-25: the hook also receives an `enabled` flag and the selected
    // persona id (null by default = "view as default").
    await waitFor(() => expect(useKpiBatchEvaluationMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      ["k1", "k2", "k3"],
      true,
      null,
      { personaId: null, factGroupId: null, deployedVersionId: "v1", principalKey: expect.any(String) },
    ));
  });

  it("renders title from i18n", async () => {
    const kpis = [makeKpi("k1", "Revenue")];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({
      data: makeBatchResponse(kpis),
      isLoading: false,
    });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(screen.getByText("kpiScorecard.title")).toBeTruthy();
  });

  it("renders filter dropdown with i18n labels", async () => {
    const kpis = [makeKpi("k1", "Revenue")];
    useKpisMock.mockReturnValue({ data: kpis, isLoading: false });
    useKpiBatchEvaluationMock.mockReturnValue({
      data: makeBatchResponse(kpis),
      isLoading: false,
    });

    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    expect(screen.getAllByText("kpiScorecard.filterLabel").length).toBeGreaterThan(0);
  });
});
describe("KPI paired working choice", () => {
  it("passes the selected group into the actual catalogue/evaluation hooks and withholds invalid-context cards", async () => {
    useKpisMock.mockReturnValue({data: [makeKpi("k1", "Revenue")], isLoading: false});
    useKpiBatchEvaluationMock.mockReturnValue({data: makeBatchResponse([makeKpi("k1", "Revenue")]), isLoading: false});
    vi.mocked(factGroupsApi.list).mockResolvedValue([{id: "sales", name: "Sales"}, {id: "cost", name: "Cost"}] as never);
    renderTab();
    await waitFor(() => expect(useKpisMock.mock.lastCall?.[4]?.principalKey).toEqual(expect.any(String)));
    // The header's View as picker writes the shared working selection; the
    // scorecard reads it.
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    await waitFor(() => expect(useKpiBatchEvaluationMock).toHaveBeenLastCalledWith("proj-1", "model-1", ["k1"], true, null, expect.objectContaining({factGroupId: "sales", deployedVersionId: "v1", principalKey: expect.any(String)})));
    expect(useKpisMock.mock.lastCall?.[4]).toEqual(expect.objectContaining({factGroupId: "sales"}));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "deleted"}));
    expect(useKpiBatchEvaluationMock.mock.lastCall?.[3]).toBe(false);
    expect(screen.queryByText("Revenue")).toBeNull();
    expect(screen.getByText("persona.scopeNotReady")).toBeInTheDocument();
  });
});
