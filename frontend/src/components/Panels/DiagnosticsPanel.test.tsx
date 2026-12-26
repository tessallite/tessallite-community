import { useBuilderStore } from "../../store/builderStore";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AxiosError } from "axios";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const useQueryLogsMock = vi.fn();
const { getRuleRuns, getPocketCandidates } = vi.hoisted(() => ({
  getRuleRuns: vi.fn().mockResolvedValue([]),
  getPocketCandidates: vi.fn(),
}));
const refreshRunsMock = vi.fn().mockReturnValue({ data: [], isLoading: false });
const useAIOptimizerRunsMock = vi.fn().mockReturnValue({ data: [], isLoading: false, isFetching: false, refetch: vi.fn() });
// F-011-15: the list returns lightweight summaries; full detail (recommendations,
// decision log, raw response) is fetched on demand via useAIOptimizerRun when a
// row is expanded.
const useAIOptimizerRunMock = vi.fn().mockReturnValue({ data: undefined, isLoading: false });

vi.mock("../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../api/hooks")>()),
  useQueryLogs: (...args: unknown[]) => useQueryLogsMock(...args),
  useModelRefreshRuns: () => refreshRunsMock(),
  useAIOptimizerRuns: (...args: unknown[]) => useAIOptimizerRunsMock(...args),
  useAIOptimizerRun: (...args: unknown[]) => useAIOptimizerRunMock(...args),
  useMeasures: () => ({ data: [] }),
  usePersonas: () => ({ data: [], isLoading: false }),
  useModels: () => ({ data: [] }),
}));

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn().mockResolvedValue({ id: "reader" }) },
  modelsApi: { get: vi.fn().mockResolvedValue({ deployed_version_id: "v1" }) },
  personasApi: { list: vi.fn().mockResolvedValue([]) },
  factGroupsApi: { list: vi.fn().mockResolvedValue([]) },
  optimizerApiClient: { getRuns: getRuleRuns, getPocketCandidates },
  // F-030-25: the query-detail dialog now lazily fetches a stored route trace.
  logsApi: { exportCsv: vi.fn(), queryTrace: vi.fn().mockResolvedValue([]) },
}));

import DiagnosticsPanel from "./DiagnosticsPanel";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { logsApi } from "../../api/client";

function renderPanel(
  messages?: Record<string, string>,
  retry: number | false = false,
  displayIdentity?: string,
  acceleration?: string,
) {
  useQueryLogsMock.mockReturnValue({
    data: {
      total: 101,
      items: [
        {
          id: "q-1",
          model_id: "model-1",
          user_identity: displayIdentity ? "embed:isolated" : "analyst@example.com",
          display_identity: displayIdentity ?? null,
          protocol: "jdbc",
          client_kind: "looker_cloud",
          acceleration,
          raw_query: "SELECT payment_id FROM modelx",
          query_fingerprint: "fp",
          route_type: "source",
          aggregate_id: null,
          rewritten_query: null,
          execution_ms: 12,
          rows_returned: 1,
          bytes_processed: 10,
          status: "success",
          error_type: null,
          error_detail: null,
          created_at: "2026-05-25T12:00:00Z",
        },
      ],
    },
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry, retryDelay: 0 } },
  });
  const panel = () => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter
        initialEntries={["/p/project-1/m/model-1"]}
      >
        <Routes>
          <Route path="/p/:projectId/m/:modelId" element={<DiagnosticsPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const tree = () => messages
    ? <I18nContext.Provider value={messages}>{panel()}</I18nContext.Provider>
    : panel();
  const view = render(tree());
  return { queryClient, rerenderPanel: () => view.rerender(tree()) };
}

describe("DiagnosticsPanel query activity permissions", () => {
  beforeEach(() => {
    localStorage.removeItem("user_role");
    vi.mocked(logsApi.queryTrace).mockClear().mockResolvedValue([]);
  });
  afterEach(() => {
    localStorage.removeItem("user_role");
    vi.restoreAllMocks();
  });

  it("removes pocket demand results and actions when the modeller becomes a viewer", async () => {
    getPocketCandidates.mockResolvedValueOnce({ items: [{
      query_fingerprint: "sales-by-region", reason_code: "too_large", demand_count: 61,
      avg_rows: 12, detail: "Demand for the regional sales pocket",
    }] });
    const user = userEvent.setup();
    try {
      renderPanel();
      await user.click(screen.getByRole("tab", { name: "Optimisation" }));
      await user.click(screen.getByRole("button", { name: "Evaluate pocket demand" }));
      expect(await screen.findByText("Demand for the regional sales pocket")).toBeInTheDocument();
      expect(screen.getByText("61")).toBeInTheDocument();
      expect(screen.getByText("Slice exceeds the size limit")).toBeInTheDocument();

      act(() => useBuilderStore.getState().setReadOnly(true));
      expect(screen.getByText("Optimizer diagnostics require model authoring access.")).toBeInTheDocument();
      expect(screen.queryByText("Demand for the regional sales pocket")).not.toBeInTheDocument();
      expect(screen.queryByText("61")).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Evaluate pocket demand" })).not.toBeInTheDocument();
      expect(screen.queryByText("No optimiser runs yet")).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Refresh" })).not.toBeInTheDocument();
    } finally {
      act(() => useBuilderStore.getState().setReadOnly(false));
    }
  });

  it("shows this model's skipped sweep as skipped, not completed", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    getRuleRuns.mockClear().mockResolvedValueOnce([{
      ran_at: "2026-05-25T12:00:00Z",
      triggered_by: "manual_model:model-1",
      candidates_found: 0,
      aggregates_created: 0,
      errors: [],
      skipped: true,
      notices: [{ reason: "sweep_busy", tenant_id: "busy", model_id: "model-1" }],
    }]);
    renderPanel();
    await userEvent.click(screen.getByRole("tab", { name: "Optimisation" }));
    expect(await screen.findByText("Another sweep prevented work for busy.")).toBeInTheDocument();
    expect(screen.getByText("Skipped")).toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
    expect(getRuleRuns).toHaveBeenCalledWith("model-1");
  });

  it("reports an AI history read error rather than showing an empty history", async () => {
    useAIOptimizerRunsMock.mockReturnValueOnce({ data: undefined, isLoading: false, isError: true });
    // Keep the error stable across the tab change.
    useAIOptimizerRunsMock.mockReturnValue({ data: undefined, isLoading: false, isError: true });
    try {
      renderPanel();
      await userEvent.click(screen.getByRole("tab", { name: "Optimisation" }));
      expect(await screen.findByText("Optimizer history could not be loaded. Try again or contact your administrator.")).toBeInTheDocument();
      expect(screen.queryByText("No optimiser runs yet")).not.toBeInTheDocument();
    } finally {
      useAIOptimizerRunsMock.mockReturnValue({ data: [], isLoading: false, isFetching: false, refetch: vi.fn() });
    }
  });

  it("hides cached rule sweep counts and errors from a modeller after admin access is revoked", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    getRuleRuns.mockClear().mockResolvedValueOnce([{
      ran_at: "2026-01-01T00:00:00Z", triggered_by: "sweep", candidates_found: 37,
      aggregates_created: 19, errors: ["source unavailable"],
    }]);
    const refreshAI = vi.fn();
    useAIOptimizerRunsMock.mockReturnValue({ data: [], isLoading: false, isFetching: false, refetch: refreshAI });
    const user = userEvent.setup();
    try {
      const { queryClient, rerenderPanel } = renderPanel();
      await user.click(screen.getByRole("tab", { name: "Optimisation" }));
      const ruleRow = (await screen.findByText("Rule-based")).closest("tr")!;
      expect(within(ruleRow).getByText("37")).toBeInTheDocument();
      expect(within(ruleRow).getByText("19")).toBeInTheDocument();
      await user.hover(within(ruleRow).getByText("1 err"));
      expect(await screen.findByRole("tooltip")).toHaveTextContent("source unavailable");

      localStorage.setItem("user_role", "member");
      rerenderPanel();
      expect(screen.queryByText("Rule-based")).not.toBeInTheDocument();
      expect(screen.queryByText("source unavailable")).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Refresh" }));
      expect(refreshAI).toHaveBeenCalledOnce();
      await act(() => queryClient.invalidateQueries({ queryKey: ["optimizerRuns"] }));
      expect(getRuleRuns).toHaveBeenCalledOnce();
    } finally {
      useAIOptimizerRunsMock.mockReturnValue({ data: [], isLoading: false, isFetching: false, refetch: vi.fn() });
    }
  });

  it("removes cached sweep counts and errors when the session is rejected", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    getRuleRuns.mockClear().mockResolvedValueOnce([{
      ran_at: "2026-01-01T00:00:00Z", triggered_by: "sweep", candidates_found: 37,
      aggregates_created: 19, errors: ["source unavailable"],
    }]);
    const user = userEvent.setup();
    try {
      renderPanel(undefined, 1);
      await user.click(screen.getByRole("tab", { name: "Optimisation" }));
      const ruleRow = (await screen.findByText("Rule-based")).closest("tr")!;
      expect(getRuleRuns).toHaveBeenCalledWith("model-1");
      expect(within(ruleRow).getByText("37")).toBeInTheDocument();
      expect(within(ruleRow).getByText("19")).toBeInTheDocument();
      await user.hover(within(ruleRow).getByText("1 err"));
      expect(await screen.findByRole("tooltip")).toHaveTextContent("source unavailable");

      getRuleRuns.mockRejectedValue(new AxiosError("Session expired", undefined, undefined, undefined, {
        status: 401,
      } as AxiosError["response"]));
      await user.click(screen.getByRole("button", { name: "Refresh" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("Optimizer history could not be loaded");
      expect(screen.queryByText("Rule-based")).not.toBeInTheDocument();
      expect(screen.queryByText("37")).not.toBeInTheDocument();
      expect(screen.queryByText("19")).not.toBeInTheDocument();
      expect(screen.queryByText("1 err")).not.toBeInTheDocument();
      expect(screen.queryByText("source unavailable")).not.toBeInTheDocument();
      expect(getRuleRuns).toHaveBeenCalledTimes(2);
    } finally {
      getRuleRuns.mockResolvedValue([]);
    }
  });

  it.each(["viewer", "modeler", "admin", ""])("keeps %s activity readable without privileged diagnostics", async (role) => {
    localStorage.setItem("user_role", role);
    const user = userEvent.setup();
    renderPanel(undefined, false, "Embedded analyst");
    expect(screen.getByText("Embedded analyst")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Export CSV" })).not.toBeInTheDocument();
    await user.click(screen.getByText("SELECT payment_id FROM modelx"));
    expect(screen.getByRole("dialog")).toHaveTextContent("SELECT payment_id FROM modelx");
    expect(screen.getByRole("dialog")).toHaveTextContent("Embedded analyst");
    expect(screen.getByRole("dialog")).not.toHaveTextContent("embed:isolated");
    expect(screen.queryByRole("button", { name: /show route trace/i })).not.toBeInTheDocument();
    expect(logsApi.queryTrace).not.toHaveBeenCalled();
  });

  it.each(["tenant_admin", "system_admin"])("lets %s download activity and inspect a stored route", async (role) => {
    localStorage.setItem("user_role", role);
    vi.mocked(logsApi.exportCsv).mockResolvedValue({ blob: new Blob(["raw_query\nSELECT 1"]), truncated: true });
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL() { return "blob:query-activity"; }
      static revokeObjectURL() {}
    });
    let downloaded: { href: string; name: string } | undefined;
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function () {
      downloaded = { href: this.href, name: this.download };
    });
    vi.mocked(logsApi.queryTrace).mockResolvedValue([
      { route_stage: "route", detail: { route_type: "source" } },
    ]);
    try {
      const user = userEvent.setup();
      renderPanel();
      await user.click(screen.getByRole("button", { name: /go to next page/i }));
      expect(useQueryLogsMock).toHaveBeenLastCalledWith("project-1", expect.objectContaining({ page: 2 }));
      const from = "2025-04-11T14:20";
      fireEvent.change(screen.getByLabelText("From"), { target: { value: from } });
      const filters = expect.objectContaining({ dateFrom: new Date(from).toISOString(), page: 1 });
      expect(useQueryLogsMock).toHaveBeenLastCalledWith("project-1", filters);
      await user.click(screen.getByRole("button", { name: "Export CSV" }));
      expect(logsApi.exportCsv).toHaveBeenCalledWith("project-1", filters);
      expect(await screen.findByText(/only the newest matching records/)).toBeInTheDocument();
      await waitFor(() => expect(downloaded).toEqual({ href: "blob:query-activity", name: "query_log_export.csv" }));
      await user.click(screen.getByText("SELECT payment_id FROM modelx"));
      await user.click(screen.getByRole("button", { name: /show route trace/i }));
      expect(await screen.findByText(/"route_type": "source"/)).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each([
    [403, "You no longer have permission to view stored route traces."],
    [500, "Could not load the stored route trace."],
  ])("reports trace HTTP %s as a failure", async (status, message) => {
    localStorage.setItem("user_role", "tenant_admin");
    vi.mocked(logsApi.queryTrace).mockRejectedValue(Object.assign(new AxiosError("Request failed"), {
      response: { status },
    }));
    const user = userEvent.setup();
    renderPanel();
    await user.click(screen.getByText("SELECT payment_id FROM modelx"));
    await user.click(screen.getByRole("button", { name: /show route trace/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByText("No stored trace for this query.")).not.toBeInTheDocument();
  });

  it("reports a successful empty trace distinctly", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    const user = userEvent.setup();
    renderPanel();
    await user.click(screen.getByText("SELECT payment_id FROM modelx"));
    await user.click(screen.getByRole("button", { name: /show route trace/i }));
    expect(await screen.findByText("No stored trace for this query.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("DiagnosticsPanel client-kind telemetry", () => {
  it("distinguishes an unknown outcome and filters unlabelled wire traffic", async () => {
    const user = userEvent.setup();
    renderPanel(undefined, false, undefined, "unrecognised");
    expect(screen.getByText("Unknown")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByLabelText("Client"));
    await user.click(await screen.findByRole("option", { name: "Unlabelled JDBC or XMLA" }));
    expect(useQueryLogsMock.mock.calls.at(-1)?.[1].clientKind).toBe("unlabelled");
  });

  it("filters Looker Cloud query logs and displays the selected query label", async () => {
    const user = userEvent.setup();
    renderPanel();

    fireEvent.mouseDown(screen.getByLabelText("Client"));
    await user.click(await screen.findByRole("option", { name: "Looker Cloud" }));

    await waitFor(() => {
      expect(
        useQueryLogsMock.mock.calls.some(
          (call) => (call[1] as { clientKind?: string }).clientKind === "looker_cloud",
        ),
      ).toBe(true);
    });

    await user.click(screen.getByText("SELECT payment_id FROM modelx"));
    expect((await screen.findAllByText("Looker Cloud")).length).toBeGreaterThan(0);
  });
});

describe("DiagnosticsPanel probe exclusion (Bug-7451)", () => {
  it("passes includeProbes=undefined by default (probes excluded)", () => {
    renderPanel();
    // The initial call should NOT pass includeProbes (undefined = excluded).
    const initialCall = useQueryLogsMock.mock.calls[0];
    expect(initialCall[1].includeProbes).toBeUndefined();
  });

  it("passes includeProbes=true when the checkbox is checked", async () => {
    const user = userEvent.setup();
    renderPanel();
    const checkbox = screen.getByRole("checkbox", { name: /include probes/i });
    await user.click(checkbox);
    await waitFor(() => {
      const lastCall = useQueryLogsMock.mock.calls[useQueryLogsMock.mock.calls.length - 1];
      expect(lastCall[1].includeProbes).toBe(true);
    });
  });
});

describe("DiagnosticsPanel expanded client-kind filter (Bug-7451)", () => {
  it("shows expanded client-kind options including headless, agent, mcp", async () => {
    const user = userEvent.setup();
    renderPanel();
    fireEvent.mouseDown(screen.getByLabelText("Client"));
    const options = await screen.findAllByRole("option");
    const optionTexts = options.map((o) => o.textContent);
    expect(optionTexts).toContain("Headless");
    expect(optionTexts).toContain("Agent");
    expect(optionTexts).toContain("MCP");
    expect(optionTexts).toContain("Excel Plugin");
    expect(optionTexts).toContain("Drill-through");
  });
});

describe("DiagnosticsPanel AI optimizer run expansion", () => {
  it("renders diagnostics_log entries with code_map when an AI run is expanded", async () => {
    const user = userEvent.setup();

    // List summary (no heavy blobs — F-011-15).
    const summary = {
      id: "ai-run-1",
      model_id: "model-1",
      triggered_by: "manual",
      status: "completed",
      is_dry_run: false,
      started_at: "2026-06-01T10:00:00Z",
      completed_at: "2026-06-01T10:01:00Z",
      llm_provider: "anthropic",
      llm_model: "claude-sonnet-4-6",
      telemetry_snapshot_id: null,
      recommendations_count: 1,
      aggregates_created: 0,
      aggregates_skipped: 0,
      error_message: null,
      raw_llm_response: null,
      analysis_notes: null,
      diagnostics_log: null,
      recommendations: [],
    };
    useAIOptimizerRunsMock.mockReturnValue({
      data: [summary],
      isLoading: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    // Detail-on-expand returns the full run with the decision log + analysis notes.
    useAIOptimizerRunMock.mockReturnValue({
      data: {
        ...summary,
        recommendations: [{
          id: "recommendation-1", grain: ["customer_country"],
          measures: [{ name: "revenue" }], rationale: null, status: "awaiting_review",
        }],
        analysis_notes: "Reviewed the top miss patterns and recommended one grain.",
        diagnostics_log: [
          { step: "masking", message: "Masked 2 opaque dimensions", code_map: { D001: "customer_country", D002: "product_category", M001: "revenue" } },
          { step: "dedup", message: "Skipped 1 canonical duplicate" },
        ],
      },
      isLoading: false,
    });

    renderPanel();

    await user.click(screen.getByRole("tab", { name: /optimisation/i }));

    const aiRow = screen.getByText("claude-sonnet-4-6").closest("tr")!;
    await user.click(aiRow);

    expect(await screen.findByText("Masked 2 opaque dimensions")).toBeInTheDocument();
    expect(screen.getByText("Skipped 1 canonical duplicate")).toBeInTheDocument();

    expect(screen.getByText(/D001/)).toBeInTheDocument();
    expect(screen.getByText("Sent for review")).toBeInTheDocument();
    expect(screen.getByText(/D001.*customer_country/)).toBeInTheDocument();
    expect(screen.getByText(/M001.*revenue/)).toBeInTheDocument();
    expect(screen.getByText(/D002/)).toBeInTheDocument();
    expect(screen.getByText(/product_category/)).toBeInTheDocument();

    // F-011-07: analysis_notes is now rendered in the expanded detail.
    expect(screen.getByText("Reviewed the top miss patterns and recommended one grain.")).toBeInTheDocument();
  });
});

describe("DiagnosticsPanel AI run status labels (F-559-04)", () => {
  it("renders the queued status through i18n, not the raw backend token", async () => {
    const user = userEvent.setup();

    // Bug-8034: a manual advisor run is durably accepted as `queued` and stays
    // there until the scheduler's dispatcher claims it, so this is what a user
    // polling the run history sees straight after triggering a run.
    useAIOptimizerRunsMock.mockReturnValue({
      data: [
        {
          id: "ai-run-queued",
          model_id: "model-1",
          triggered_by: "manual",
          status: "queued",
          // Bug-9407-SPA: the shipped advisor's preview mode is visible in
          // the same status surface as the durable queued state.
          is_dry_run: true,
          started_at: "2026-08-11T10:00:00Z",
          completed_at: null,
          llm_provider: null,
          llm_model: "claude-pending-marker",
          telemetry_snapshot_id: null,
          recommendations_count: 0,
          aggregates_created: 0,
          aggregates_skipped: 0,
          error_message: null,
          raw_llm_response: null,
          analysis_notes: null,
          diagnostics_log: null,
          recommendations: [],
        },
      ],
      isLoading: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    useAIOptimizerRunMock.mockReturnValue({ data: undefined, isLoading: false });

    renderPanel();
    await user.click(screen.getByRole("tab", { name: /optimisation/i }));

    const row = (await screen.findByText("claude-pending-marker")).closest("tr")!;
    expect(row.textContent).toContain("Queued");
    expect(row.textContent).not.toContain("queued");
    expect(row.textContent).toContain("Dry run");
  });
});

describe("DiagnosticsPanel backend error i18n (Bug-7106)", () => {
  it("localizes a known AI-optimiser error sentence instead of rendering it verbatim", async () => {
    const user = userEvent.setup();
    useAIOptimizerRunsMock.mockReturnValue({
      data: [
        {
          id: "ai-run-fail",
          model_id: "model-1",
          triggered_by: "manual",
          status: "failed",
          is_dry_run: false,
          started_at: "2026-08-11T10:00:00Z",
          completed_at: "2026-08-11T10:01:00Z",
          llm_provider: "anthropic",
          llm_model: "claude-sonnet-4-6",
          telemetry_snapshot_id: null,
          recommendations_count: 0,
          aggregates_created: 0,
          aggregates_skipped: 0,
          error_message:
            "Model has no data target configured. Assign a target before running the AI optimiser.",
          raw_llm_response: null,
          analysis_notes: null,
          diagnostics_log: null,
          recommendations: [],
        },
      ],
      isLoading: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    useAIOptimizerRunMock.mockReturnValue({ data: undefined, isLoading: false });

    const marked: Record<string, string> = {};
    for (const key of Object.keys(en as Record<string, string>)) {
      marked[key] = `‹${key}›`;
    }
    renderPanel(marked);
    await user.click(screen.getByRole("tab", { name: /optimisation/i }));

    const row = (await screen.findByText("claude-sonnet-4-6")).closest("tr")!;
    await user.click(row);

    expect(
      await screen.findByText("‹diagnostics.backendError.noDataTarget›"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "Model has no data target configured. Assign a target before running the AI optimiser.",
      ),
    ).toBeNull();
  });

  it("passes unmappable backend prose through verbatim", async () => {
    const user = userEvent.setup();
    useAIOptimizerRunsMock.mockReturnValue({
      data: [
        {
          id: "ai-run-fail2",
          model_id: "model-1",
          triggered_by: "manual",
          status: "failed",
          is_dry_run: false,
          started_at: "2026-08-11T10:00:00Z",
          completed_at: "2026-08-11T10:01:00Z",
          llm_provider: "anthropic",
          llm_model: "claude-sonnet-4-6",
          telemetry_snapshot_id: null,
          recommendations_count: 0,
          aggregates_created: 0,
          aggregates_skipped: 0,
          error_message: 'relation "public.orders" does not exist',
          raw_llm_response: null,
          analysis_notes: null,
          diagnostics_log: null,
          recommendations: [],
        },
      ],
      isLoading: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    useAIOptimizerRunMock.mockReturnValue({ data: undefined, isLoading: false });

    renderPanel(en as Record<string, string>);
    await user.click(screen.getByRole("tab", { name: /optimisation/i }));

    const row = (await screen.findByText("claude-sonnet-4-6")).closest("tr")!;
    await user.click(row);

    expect(
      await screen.findByText(/relation "public\.orders" does not exist/),
    ).toBeInTheDocument();
  });
});


it("labels the actual refresh origin and makes newest-first order visible", async () => {
  refreshRunsMock.mockReturnValue({ data: [
    { id: "r1", aggregate_definition_id: "a1", aggregate_table: "aggregate-one",
      started_at: "2026-09-12T19:35:50Z", status: "completed", refresh_mode: "full",
      rows_written: 2, duration_ms: 100, triggered_by: "optimizer_backfill" },
    { id: "r2", aggregate_definition_id: "a2", aggregate_table: "aggregate-two",
      started_at: "2026-09-12T19:35:48Z", status: "completed", refresh_mode: "full",
      rows_written: 2, duration_ms: 100, triggered_by: "api" },
  ], isLoading: false });
  try {
    renderPanel();
    await userEvent.click(screen.getByRole("tab", { name: /aggregations/i }));
    expect(screen.getByText("Optimiser: add missing measures")).toBeInTheDocument();
    expect(screen.getByText("Manual refresh")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: /started/i })).toHaveAttribute("aria-sort", "descending");
  } finally {
    refreshRunsMock.mockReturnValue({ data: [], isLoading: false });
  }
});
