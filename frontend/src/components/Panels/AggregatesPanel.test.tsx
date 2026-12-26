/**
 * F-010-01 — the predictive preview/approval UI must be reachable from the
 * Aggregates panel. Regression for the panel-consolidation refactor that
 * orphaned PredictiveAggregatesPanel: clicking the Predictive tab must show
 * the budget controls AND the scored candidate table, and an approval-gated
 * model must surface the pending-approval indicator.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, act, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const getPredictivePreviewMock = vi.fn();
const getModelROIMock = vi.fn().mockResolvedValue([]);
const setPolicyMock = vi.fn();
const listAggregatesMock = vi.fn().mockResolvedValue([]);

vi.mock("../../api/client", () => ({
  aggregatesApi: {
    delete: vi.fn(),
    setPolicy: (...args: unknown[]) => setPolicyMock(...args),
    getPolicy: vi.fn().mockRejectedValue({ isAxiosError: true, response: { status: 404 } }),
    getIncrementalOptions: vi.fn().mockResolvedValue({ columns: [], selected_column_id: null }),
  },
  dataQualityApi: { aggregateViolationSummary: vi.fn().mockResolvedValue({}) },
  modelsApi: { update: vi.fn() },
  optimizerApiClient: {
    getModelROI: (...args: unknown[]) => getModelROIMock(...args),
    getPredictivePreview: (...args: unknown[]) =>
      getPredictivePreviewMock(...args),
    runPredictiveBuild: vi.fn(),
  },
  hierarchiesApi: { grainSuggestions: vi.fn().mockResolvedValue([]) },
}));

vi.mock("../../api/hooks", async () => {
 const { useQuery } = await vi.importActual<typeof import("@tanstack/react-query")>("@tanstack/react-query");
 return {
  useAggregates: (projectId: string, modelId: string) => useQuery({ queryKey: ["aggregates", projectId, modelId], queryFn: () => listAggregatesMock() }),
  useModel: () => ({
    data: {
      id: "model-1",
      status: "active",
      aggregations_enabled: true,
      include_all_measures: true,
      predictive_requires_approval: true,
      predictive_eviction_policy: "predicted_first",
      predictive_storage_budget_bytes: null,
      predictive_storage_budget_count: null,
    },
  }),
  usePersonas: () => ({ data: [] }),
 };
});

vi.mock("../Confirm", () => ({
  useConfirm: () => async () => true,
}));

// The build half of the predictive panel is tenant_admin-gated (review F-1);
// this suite exercises the admin persona the approval flow targets.
vi.mock("../../auth/currentUser", () => ({
  isTenantAdmin: () => true,
  isSystemAdmin: () => false,
  canEditModelConfig: () => true,
  currentUserRole: () => "tenant_admin",
}));

vi.mock("./AggregateDrawer", () => ({ default: () => null }));

import AggregatesPanel from "./AggregatesPanel";
import { I18nContext } from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";

function renderPanel(messages: Record<string, string> = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
      <MemoryRouter initialEntries={["/p/project-1/m/model-1"]}>
        <Routes>
          <Route path="/p/:projectId/m/:modelId" element={<AggregatesPanel />} />
        </Routes>
      </MemoryRouter>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  return { ...view, qc };
}

describe("AggregatesPanel — Predictive tab", () => {
  beforeEach(() => {
    getPredictivePreviewMock.mockReset();
    getPredictivePreviewMock.mockResolvedValue({
      model_id: "model-1",
      candidates: [
        {
          grain: ["region", "month"],
          measure_names: ["total_sales"],
          fact_table: "public.sales",
          score: 0.87,
          served_demand_share: 0.62,
          row_reduction: 50000,
          estimated_rows: 1200,
          rationale: "Low-cardinality grain (50000× reduction)",
        },
      ],
    });
  });

  it("reaches the candidate table and approval indicator from the Predictive tab", async () => {
    renderPanel();
    const user = userEvent.setup();

    await user.click(screen.getByTestId("agg-tab-predictive"));

    // budget/eviction controls are still there
    expect(
      await screen.findByTestId("agg-tab-content-predictive"),
    ).toBeInTheDocument();

    // the previously orphaned preview panel is mounted: candidates visible
    expect(await screen.findByText("public.sales")).toBeInTheDocument();
    expect(await screen.findByText("50,000×")).toBeInTheDocument();

    // approval-gated model surfaces the pending queue indicator
    expect(
      await screen.findByTestId("predictive-approval-pending"),
    ).toBeInTheDocument();
  });
});


describe("Aggregate list loading and rebuild selection", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setReadOnly(false);
    getModelROIMock.mockReset().mockResolvedValue([]);
    listAggregatesMock.mockReset().mockResolvedValue([]);
  });

  it("shows an initial error and retries through the query owner", async () => {
    listAggregatesMock.mockRejectedValueOnce(new Error("list unavailable")).mockResolvedValue([]);
    renderPanel();
    expect(await screen.findByText("list unavailable")).toBeInTheDocument();
    expect(screen.queryByText("None")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("None")).toBeInTheDocument();
    expect(screen.queryByText("list unavailable")).not.toBeInTheDocument();
    expect(listAggregatesMock).toHaveBeenCalledTimes(2);
  });

  it("retains rows with an explicit refresh error", async () => {
    listAggregatesMock.mockResolvedValueOnce([{ id: "fresh", status: "fresh", physical_table_name: "kept aggregate", grain: [] }])
      .mockRejectedValue(new Error("refresh unavailable"));
    const { qc } = renderPanel();
    await screen.findByText("kept aggregate");
    await act(() => qc.invalidateQueries({ queryKey: ["aggregates"] }));
    expect(await screen.findByText("refresh unavailable")).toBeInTheDocument();
    expect(screen.getByText("kept aggregate")).toBeInTheDocument();
    expect(screen.queryByText("None")).not.toBeInTheDocument();
  });

  it("hides cached savings and usage scores when the modeller becomes a viewer", async () => {
    listAggregatesMock.mockResolvedValue([{ id: "sales", status: "fresh", physical_table_name: "sales_summary", grain: ["region"] }]);
    getModelROIMock.mockResolvedValue([{
      aggregate_id: "sales", storage_efficiency: 3, hit_count: 10,
      daily_cost_savings: { accelerated_runs: 1, measured: { amount: 12.34, matched_runs: 1 }, estimated: null },
    }]);
    const { qc } = renderPanel();
    expect(await screen.findByText("Cost estimate 12.34/day")).toBeInTheDocument();
    expect(screen.getByText("Score 3")).toBeInTheDocument();

    act(() => useBuilderStore.getState().setReadOnly(true));
    expect(screen.getByText("sales_summary")).toBeInTheDocument();
    expect(screen.queryByText("Cost estimate 12.34/day")).not.toBeInTheDocument();
    expect(screen.queryByText("Score 3")).not.toBeInTheDocument();
    await act(() => qc.invalidateQueries({ queryKey: ["agg-roi"] }));
    expect(getModelROIMock).toHaveBeenCalledTimes(1);
  });

  it("lists refresh schedules for exactly the rebuildable statuses", async () => {
    const statuses = ["fresh", "stale", "failed", "pending", "invalidating", "disabled", "retired", "invalid"];
    listAggregatesMock.mockResolvedValue(statuses.map(status => ({ id: status, status, physical_table_name: `agg_${status}`, grain: [], columns: [] })));
    renderPanel();
    await screen.findByText("agg_retired");
    await userEvent.click(screen.getByTestId("agg-tab-refresh"));
    await screen.findByTestId("refresh-schedule-stale");
    for (const status of ["fresh", "failed", "pending", "invalidating", "invalid"]) {
      expect(screen.getByTestId(`refresh-schedule-${status}`)).toBeInTheDocument();
    }
    expect(screen.queryByTestId("refresh-schedule-retired")).not.toBeInTheDocument();
    expect(screen.queryByTestId("refresh-schedule-disabled")).not.toBeInTheDocument();
  });
});

it("warns about a failed rebuild policy save in a translated interface", async () => {
  listAggregatesMock.mockResolvedValue([
    { id: "sales", status: "fresh", physical_table_name: "sales_summary", grain: [], columns: [] },
  ]);
  setPolicyMock.mockRejectedValueOnce(new Error("unavailable"));
  renderPanel({ "aggregates.refreshSavePartial": "{{ok}} gespeichert, {{failed}} fehlgeschlagen" });
  const user = userEvent.setup();
  await user.click(await screen.findByTestId("agg-tab-refresh"));
  const row = await screen.findByTestId("refresh-schedule-sales");
  await user.click(within(row).getByRole("combobox", { name: "Rebuild frequency" }));
  await user.click(await screen.findByRole("option", { name: "Every week on Monday at 5:00 AM" }));
  await user.click(screen.getByTestId("refresh-save-all"));
  const feedback = await screen.findByText("0 gespeichert, 1 fehlgeschlagen");
  expect(feedback.closest('[role="alert"]')).toHaveClass("MuiAlert-standardWarning");
});
