/**
 * Bug-10009: "Rebuild all" must name every aggregate that failed and say why.
 *
 * handleRefreshAll counted failures and discarded both the refused request's
 * detail and a completed run's error_message, so the operator saw
 * "1 rebuilt, 1 failed, 1 blocked." with no way to tell which aggregate or what to fix.
 *
 * Guard: these tests. Tier: T1.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const refreshAllMock = vi.fn();

vi.mock("../../api/client", () => ({
  aggregatesApi: { delete: vi.fn() },
  dataQualityApi: { aggregateViolationSummary: vi.fn().mockResolvedValue({}) },
  modelsApi: { update: vi.fn() },
  optimizerApiClient: { getModelROI: vi.fn().mockResolvedValue([]) },
  schedulerApiClient: {
    refreshAll: (...args: unknown[]) => refreshAllMock(...args),
  },
}));

vi.mock("../../api/hooks", () => ({
  useAggregates: () => ({
    data: [
      { id: "agg-ok", status: "fresh", physical_table_name: "agg_sales_month" },
      { id: "agg-refused", status: "fresh", physical_table_name: "agg_balance_dispute" },
      { id: "agg-run-failed", status: "fresh", physical_table_name: "agg_nps_trailing" },
    ],
    isLoading: false,
  }),
  useModel: () => ({ data: { id: "model-1", status: "active", aggregations_enabled: true } }),
  usePersonas: () => ({ data: [] }),
}));

vi.mock("../Confirm", () => ({ useConfirm: () => async () => true }));
vi.mock("../../auth/useCanAuthorModel", () => ({ useCanAuthorModel: () => true }));
vi.mock("./AggregateDrawer", () => ({ default: () => null }));
vi.mock("../Aggregates/AggregateCard", () => ({ default: () => null }));

import AggregatesPanel from "./AggregatesPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/project-1/m/model-1"]}>
        <Routes>
          <Route path="/p/:projectId/m/:modelId" element={<AggregatesPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  refreshAllMock.mockReset();
});

describe("AggregatesPanel — Rebuild all", () => {
  it("lists each failed aggregate with its reason", async () => {
    refreshAllMock.mockResolvedValue({
      rebuilt: 1,
      failures: [
        { id: "pocket-1", name: "pocket_sales", reason: "No connection.", blocked: false, kind: "pocket" },
        { id: "nq-1", name: "top_orders", reason: "No connection.", blocked: false, kind: "named_query" },
        { id: "agg-refused", name: "agg_balance_dispute", reason: "NO_JOIN_PATH: dispute_flag is not joined to the measure", blocked: false },
        { id: "agg-run-failed", name: "agg_nps_trailing", reason: "An upstream refresh did not complete.", blocked: true },
      ],
    });
    renderPanel();
    const user = userEvent.setup();

    await user.click(screen.getByTestId("rebuild-all-btn"));

    const alert = await screen.findByTestId("refresh-all-result");
    expect(refreshAllMock).toHaveBeenCalledExactlyOnceWith("project-1", "model-1");
    expect(alert).toHaveTextContent("1 rebuilt, 3 failed, 1 blocked.");
    expect(
      within(alert).getByTestId("refresh-all-failure-agg-refused"),
    ).toHaveTextContent(
      "agg_balance_dispute: NO_JOIN_PATH: dispute_flag is not joined to the measure",
    );
    expect(
      within(alert).getByTestId("refresh-all-failure-agg-run-failed"),
    ).toHaveTextContent("agg_nps_trailing: An upstream refresh did not complete.");
    expect(within(alert).queryByTestId("refresh-all-failure-agg-ok")).toBeNull();
    expect(within(alert).getByTestId("refresh-all-failure-pocket-1")).toHaveTextContent(
      "Pocket table pocket_sales: No connection.",
    );
    expect(within(alert).getByTestId("refresh-all-failure-nq-1")).toHaveTextContent(
      "Named Query top_orders: No connection.",
    );
  });

  it("shows a batch request refusal", async () => {
    refreshAllMock.mockRejectedValue({ response: { data: { detail: "Refresh dependencies contain a cycle" } } });
    renderPanel();
    await userEvent.setup().click(screen.getByTestId("rebuild-all-btn"));
    expect(await screen.findByText("Refresh dependencies contain a cycle")).toBeInTheDocument();
  });

  it("reports success without a failure list when every rebuild succeeds", async () => {
    refreshAllMock.mockResolvedValue({ rebuilt: 3, failures: [] });
    renderPanel();
    const user = userEvent.setup();

    await user.click(screen.getByTestId("rebuild-all-btn"));

    const alert = await screen.findByTestId("refresh-all-result");
    expect(alert).toHaveTextContent("All 3 stored results rebuilt successfully.");
    expect(within(alert).queryByRole("list")).toBeNull();
  });
});
