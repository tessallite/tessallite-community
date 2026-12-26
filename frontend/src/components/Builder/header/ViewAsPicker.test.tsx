import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../../../i18n";
import en from "../../../i18n";
import { useBuilderStore } from "../../../store/builderStore";
import { alertsApi, dataQualityApi, factGroupsApi, measuresApi, modelsApi, personasApi } from "../../../api/client";
import ViewAsPicker from "./ViewAsPicker";
import PersonaViewBanner from "./PersonaViewBanner";
import ModelHealthPanel from "../../ModelHealth/ModelHealthPanel";

vi.mock("../../../api/client", async (orig) => {
  const actual = await orig<typeof import("../../../api/client")>();
  return {
    ...actual,
    modelsApi: { ...actual.modelsApi, get: vi.fn().mockResolvedValue({ deployed_version_id: "v1" }), update: vi.fn().mockResolvedValue({}) },
    authApi: { me: vi.fn().mockResolvedValue({ id: "reader" }) },
    factGroupsApi: { list: vi.fn().mockResolvedValue([]) },
    personasApi: {
      list: vi.fn().mockResolvedValue([]),
      get: vi.fn().mockRejectedValue(new Error("Persona policy requires modeller access")),
    },
    alertsApi: {
      list: vi.fn().mockResolvedValue([]),
      count: vi.fn().mockResolvedValue({ total: 0, filtered_total: 0 }),
      dismiss: vi.fn(),
      revalidate: vi.fn(),
    },
    aggregatesApi: { list: vi.fn().mockResolvedValue([]) },
    dimensionsApi: { list: vi.fn().mockResolvedValue([{ id: "invalid", name: "Invalid global dimension", is_invalid: true }]) },
    measuresApi: { list: vi.fn().mockResolvedValue([]) },
    schemaChangesApi: { list: vi.fn().mockResolvedValue([]) },
    joinPopulationHealthApi: { get: vi.fn().mockResolvedValue({ items: [] }) },
    dataQualityApi: { list: vi.fn().mockResolvedValue([]) },
    optimizerApiClient: { getColdStartLatency: vi.fn().mockResolvedValue(null), getPredictivePreview: vi.fn().mockResolvedValue(null) },
  };
});

vi.mock("../../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../../api/hooks")>()),
  useMetrics: () => ({ data: null }),
  useModelRefreshRuns: () => ({ data: [] }),
  useAIOptimizerRuns: () => ({ data: [] }),
  useOptimizerRuns: () => ({ data: [] }),
  useFactGroupAssistant: () => ({ data: null }),
}));

function renderWith(node: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en as Record<string, string>}>{node}</I18nContext.Provider>
    </QueryClientProvider>,
  );
}

const key = JSON.stringify(["proj-1", "model-1"]);
const marketId = "0894165b-52c3-463d-b557-79b7623b609d";

describe("View as picker (redesign spec 5)", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setReadOnly(false);
    vi.mocked(alertsApi.list).mockResolvedValue([]);
    vi.mocked(alertsApi.dismiss).mockReset();
    vi.mocked(alertsApi.revalidate).mockReset();
    vi.mocked(dataQualityApi.list).mockResolvedValue([]);
    vi.mocked(measuresApi.list).mockResolvedValue([]);
    // The signed-in principal owns the working selection; set it up front so
    // resolving /me does not clear a selection made in the test.
    useBuilderStore.getState().setWorkingPrincipal(JSON.stringify(["", "reader"]));
    vi.mocked(modelsApi.get).mockResolvedValue({ deployed_version_id: "v1", caller_can_author: true } as never);
    vi.mocked(factGroupsApi.list).mockResolvedValue([{ id: "sales", name: "Sales" }, { id: "cost", name: "Cost" }] as never);
    vi.mocked(personasApi.list).mockResolvedValue([{ id: "p1", name: "Finance" }] as never);
  });

  it("is one eye button that opens the choices and closes on a choice", async () => {
    renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    const button = screen.getByTestId("persona-picker");
    expect(button).toHaveAccessibleName("View as");
    expect(screen.queryByRole("combobox")).toBeNull();
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.click(button);
    const menu = await screen.findByRole("menu", { name: "View as" });
    await waitFor(() => expect(within(menu).getByRole("menuitem", { name: "Finance" })).toBeInTheDocument());
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Finance" }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(useBuilderStore.getState().workingSelections[key]).toEqual({ personaId: "p1", factGroupId: null });
    expect(button).toHaveAttribute("data-active", "true");
    expect(button).toHaveAccessibleName("View as: Finance");
  });

  it("fact group is its own icon menu that writes the shared selection and restores it on remount", async () => {
    const { unmount } = renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    const button = await screen.findByTestId("fact-group-picker");
    expect(button).toHaveAccessibleName("Fact group");
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.click(button);
    const menu = await screen.findByRole("menu", { name: "Fact group" });
    expect(within(menu).queryByRole("menuitem", { name: "Finance" })).toBeNull();
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Sales" }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(useBuilderStore.getState().workingSelections[key]).toEqual({ personaId: null, factGroupId: "sales" });
    unmount();
    renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    await waitFor(() => expect(screen.getByTestId("fact-group-picker")).toHaveAccessibleName("Fact group: Sales"));
    expect(modelsApi.update).not.toHaveBeenCalled();
  });

  it("hides the fact group icon when the model has one fact group or none", async () => {
    vi.mocked(factGroupsApi.list).mockResolvedValue([{ id: "sales", name: "Sales" }] as never);
    renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    await waitFor(() => expect(factGroupsApi.list).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByTestId("persona-picker")).toBeEnabled());
    expect(screen.queryByTestId("fact-group-picker")).toBeNull();
  });

  it("the persona menu holds personas only", async () => {
    renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    await waitFor(() => expect(screen.getByTestId("persona-picker")).toBeEnabled());
    await userEvent.click(screen.getByTestId("persona-picker"));
    const menu = await screen.findByRole("menu", { name: "View as" });
    await waitFor(() => expect(within(menu).getByRole("menuitem", { name: "Finance" })).toBeInTheDocument());
    expect(within(menu).queryByRole("menuitem", { name: "Sales" })).toBeNull();
  });

  it("Automatic clears the persona", async () => {
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", { personaId: "p1" }));
    renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    await waitFor(() => expect(screen.getByTestId("persona-picker")).toBeEnabled());
    await userEvent.click(screen.getByTestId("persona-picker"));
    const menu = await screen.findByRole("menu", { name: "View as" });
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Automatic (current access)" }));
    expect(useBuilderStore.getState().workingSelections[key]?.personaId).toBeNull();
    expect(screen.getByTestId("persona-picker")).toHaveAttribute("data-active", "false");
  });

  it("lists every persona, not only audience personas", async () => {
    renderWith(<ViewAsPicker projectId="proj-1" modelId="model-1" />);
    await waitFor(() => expect(personasApi.list).toHaveBeenCalled());
    const audienceModes = vi.mocked(personasApi.list).mock.calls.map((call) => call[2]?.forAudience);
    // View as retains the complete authoring list; the shared scope hook also
    // asks the authoritative audience-aware endpoint for Automatic verdicts.
    expect(audienceModes).toContain(false);
    expect(audienceModes).toContain(true);
  });

  it.each([
    { role: "viewer", canAuthor: false, filters: {}, message: "Mandatory filters apply." },
    { role: "modeller", canAuthor: true, filters: { [marketId]: "domestic" }, message: "Mandatory scope: Sales market = domestic" },
  ])("shows the available mandatory scope for a $role and clears it on Exit", async ({ canAuthor, filters, message }) => {
    vi.mocked(modelsApi.get).mockResolvedValue({
      deployed_version_id: "v1", caller_can_author: canAuthor,
    } as never);
    vi.mocked(personasApi.list).mockResolvedValue([{
      id: "p1", name: "Finance", default_filters: filters, has_mandatory_filters: true,
    }] as never);
    renderWith(<PersonaViewBanner
      projectId="proj-1"
      modelId="model-1"
      dimensions={[{ id: marketId, name: "sales_market", display_name: "Sales market" }]}
    />);
    expect(screen.queryByTestId("persona-view-banner")).toBeNull();
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", { personaId: "p1" }));
    const banner = await screen.findByTestId("persona-view-banner");
    await waitFor(() => expect(banner).toHaveTextContent("Viewing as Finance."));
    await waitFor(() => expect(banner).toHaveTextContent(message));
    expect(banner).toHaveAttribute("role", "status");
    fireEvent.click(screen.getByTestId("exit-persona-view"));
    expect(useBuilderStore.getState().workingSelections[key]?.personaId).toBeNull();
    expect(screen.queryByTestId("persona-view-banner")).toBeNull();
  });

  it("states what a fact-group-only scope hides on the canvas", async () => {
    renderWith(<PersonaViewBanner projectId="proj-1" modelId="model-1" />);
    act(() => useBuilderStore.getState().setCanvasScopeReadout({ hiddenTables: 2, excludedFields: 0 }));
    expect(await screen.findByTestId("canvas-scope-readout")).toHaveTextContent("2 hidden");
    expect(screen.queryByTestId("persona-view-banner")).toBeNull();
  });

  it("shows model-wide faults in Model Health while the builder persona changes", async () => {
    vi.mocked(personasApi.list).mockResolvedValue([
      { id: "p1", name: "Finance" }, { id: "p2", name: "Sales" },
    ] as never);
    vi.mocked(measuresApi.list).mockResolvedValue([
      { id: "invalid-measure", name: "Invalid global measure", is_invalid: true },
    ] as never);
    act(() => useBuilderStore.getState().setMiniTab("matrix"));
    renderWith(<>
      <ViewAsPicker projectId="proj-1" modelId="model-1" />
      <ModelHealthPanel projectId="proj-1" modelId="model-1" />
    </>);
    expect(await screen.findByText("Invalid global dimension")).toBeInTheDocument();
    expect(screen.getByText("Invalid global measure")).toBeInTheDocument();
    expect(await screen.findByText("No alerts match the current filters.")).toBeInTheDocument();
    expect(screen.queryByText("No invalid dimensions or measures in this section.")).not.toBeInTheDocument();

    const user = userEvent.setup();
    const picker = screen.getByTestId("persona-picker");
    await waitFor(() => expect(picker).toBeEnabled());
    for (const persona of ["Finance", "Sales"]) {
      await user.click(picker);
      const choices = await screen.findByRole("menu", { name: "View as" });
      await user.click(await within(choices).findByRole("menuitem", { name: persona }));
      await waitFor(() => expect(screen.queryByRole("menu", { name: "View as" })).not.toBeInTheDocument());
      expect(picker).toHaveAccessibleName(`View as: ${persona}`);
      expect(screen.getByText("Invalid global dimension")).toBeInTheDocument();
      expect(screen.getByText("Invalid global measure")).toBeInTheDocument();
      expect(screen.queryByRole("combobox", { name: "Persona scope" })).not.toBeInTheDocument();
      expect(screen.queryByText(`Viewing as ${persona}.`)).not.toBeInTheDocument();
      expect(screen.queryByText(/^Model Health scope:/)).not.toBeInTheDocument();
    }
  });

  it("distinguishes an incomplete data quality check from an unavailable result and a pass", async () => {
    vi.mocked(dataQualityApi.list).mockResolvedValue([
      { id: "failed", name: "Required email", rule_type: "not_null", severity: "warn", is_enabled: true,
        last_checked_at: "2026-01-01T12:00:00Z", last_violation_count: null, last_check_error: "Deploy the model before checking its query results." },
      { id: "withheld", name: "Restricted count", rule_type: "range", severity: "warn", is_enabled: true,
        last_checked_at: "2026-01-01T12:00:00Z", last_violation_count: null, last_check_error: null },
      { id: "passed", name: "Valid quantity", rule_type: "range", severity: "warn", is_enabled: true,
        last_checked_at: "2026-01-01T12:00:00Z", last_violation_count: 0, last_check_error: null },
    ] as never);
    renderWith(<ModelHealthPanel projectId="proj-1" modelId="model-1" />);
    const failed = await screen.findByRole("row", { name: /Required email/ });
    expect(within(failed).getByText("Could not run")).toBeInTheDocument();
    expect(within(failed).getByText("Deploy the model before checking its query results.")).toBeInTheDocument();
    const withheld = screen.getByRole("row", { name: /Restricted count/ });
    expect(within(withheld).getByText("Result unavailable")).toBeInTheDocument();
    expect(screen.queryByText("Valid quantity")).not.toBeInTheDocument();
    expect(screen.queryByText("No active data quality violations.")).not.toBeInTheDocument();
  });

  const modelAlert = {
    id: "alert-1", title: "Broken relationship", severity: "warning",
    category: "schema_drift", last_seen_at: "2026-01-01T12:00:00Z", occurrence_count: 1,
  };

  it("shows model alerts to viewers without offering Re-check or Dismiss", async () => {
    vi.mocked(modelsApi.get).mockResolvedValue({ deployed_version_id: "v1", caller_can_author: false } as never);
    vi.mocked(alertsApi.list).mockImplementation(async (_project, _model, filters) =>
      filters?.category ? [] : [modelAlert] as never);
    renderWith(<ModelHealthPanel projectId="proj-1" modelId="model-1" />);
    expect(await screen.findByText("Broken relationship")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Re-check model" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dismiss" })).not.toBeInTheDocument();
  });

  it("shows the server's Re-check and Dismiss refusals to a modeller", async () => {
    vi.mocked(alertsApi.list).mockImplementation(async (_project, _model, filters) =>
      filters?.category ? [] : [modelAlert] as never);
    vi.mocked(alertsApi.revalidate).mockRejectedValue({ response: { status: 403, data: { detail: "Re-check access expired." } } });
    vi.mocked(alertsApi.dismiss).mockRejectedValue({ response: { status: 403, data: { detail: "Dismiss access expired." } } });
    renderWith(<ModelHealthPanel projectId="proj-1" modelId="model-1" />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Re-check model" }));
    expect(await screen.findByText("Re-check access expired.")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Dismiss" }));
    expect(await screen.findByText("Dismiss access expired.")).toBeInTheDocument();
    expect(screen.getByText("Broken relationship")).toBeInTheDocument();
  });

  it("shows the data quality load error instead of reporting no active violations", async () => {
    vi.mocked(dataQualityApi.list).mockRejectedValue({ message: "Network Error" });
    renderWith(<ModelHealthPanel projectId="proj-1" modelId="model-1" />);
    expect(await screen.findByText("Could not load data quality rules.")).toBeInTheDocument();
    expect(screen.queryByText("No active data quality violations.")).not.toBeInTheDocument();
  });

  it("keeps shared calculation faults unknown when their alerts fail to load", async () => {
    vi.mocked(alertsApi.list).mockImplementation(async (_project, _model, filters) => {
      if (filters?.category === "invalid_shared_calculation") throw { message: "Network Error" };
      return [];
    });
    renderWith(<ModelHealthPanel projectId="proj-1" modelId="model-1" />);
    expect(await screen.findByText("Could not load shared calculations and composite measures.")).toBeInTheDocument();
    expect(screen.queryByText("No shared calculation or composite measure faults were reported.")).not.toBeInTheDocument();
  });

  it("keeps known structural faults visible when another catalogue fails", async () => {
    vi.mocked(measuresApi.list).mockRejectedValue({ message: "Network Error" });
    renderWith(<ModelHealthPanel projectId="proj-1" modelId="model-1" />);
    expect(await screen.findByText("Could not load invalid model objects.")).toBeInTheDocument();
    expect(await screen.findByText("Invalid global dimension")).toBeInTheDocument();
    expect(screen.queryByText("No invalid dimensions or measures in this section.")).not.toBeInTheDocument();
  });
});
