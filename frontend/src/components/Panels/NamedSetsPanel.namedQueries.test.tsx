import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";
import type { NamedQuery } from "../../api/types";
import NamedSetsPanel from "./NamedSetsPanel";
import QueryPanel from "./QueryPanel";
import { useBuilderStore } from "../../store/builderStore";

const modelMock = vi.fn();
const personasMock = vi.fn();
const listSetsMock = vi.fn();
const listNqMock = vi.fn();
const catalogueMock = vi.fn();
const deleteNqMock = vi.fn();
const mockIsTenantAdmin = vi.fn();
const mockNeedsSaveOrDeploy = vi.fn();

vi.mock("../../api/client", () => ({
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {get: () => modelMock()},
  measuresApi: {list: vi.fn().mockResolvedValue([])},
  personasApi: {list: () => personasMock()},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales"}, {id: "cost"}])},
  queryRouterApiClient: {namedObjects: (...args: unknown[]) => catalogueMock(...args)},
  fieldCompatibilityApi: {
    get: vi.fn(async (_project, _model, scope) => ({field_surface: {model_id: "model-1", deployed_version_id: "v1", fact_group_id: scope.factGroupId, persona_id: scope.personaId, measure_ids: [], dimension_ids: [], column_ids: [], uda_ids: [], hierarchy_ids: []}})),
    surface: vi.fn().mockResolvedValue({
      model_id: "model-1", deployed_version_id: "v1", persona_id: null, fact_group_id: null,
      measures: [], composite_operand_models: {},
    }),
  },
  namedSetsApi: {
    _cachedMemberCap: 1000,
    list: (...args: unknown[]) => listSetsMock(...args),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    validate: vi.fn(),
    preview: vi.fn(),
    versions: vi.fn().mockResolvedValue([]),
    revert: vi.fn(),
    certify: vi.fn(),
    deprecate: vi.fn(),
    listUsage: vi.fn().mockResolvedValue([]),
    reportUsage: vi.fn().mockResolvedValue({}),
    refresh: vi.fn().mockResolvedValue({ id: "ns1", builder_definition: { members: [] } }),
  },
  namedQueriesApi: {
    list: (...args: unknown[]) => listNqMock(...args),
    get: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: (...args: unknown[]) => deleteNqMock(...args),
    validate: vi.fn(),
    refresh: vi.fn(),
    listRuns: vi.fn().mockResolvedValue([]),
  },
  projectSettingsApi: {
    list: vi.fn().mockResolvedValue([]),
  },
  dimensionsApi: {
    list: vi.fn().mockResolvedValue([]),
  },
  preferencesApi: {
    get: vi.fn().mockResolvedValue({ favourites: { kpi: [], named_set: [] }, recently_used: { kpi: [], named_set: [] } }),
    toggleFavourite: vi.fn().mockResolvedValue({ favourited: true }),
    recordRecentlyUsed: vi.fn().mockResolvedValue({ recorded: true }),
  },
}));

vi.mock("../../auth/currentUser", () => ({
  isTenantAdmin: () => mockIsTenantAdmin(),
  canEditModelConfig: () => true,
}));

vi.mock("../../store/useModelEditorStore", async (original) => ({
  ...(await original<typeof import("../../store/useModelEditorStore")>()),
  useModelNeedsSaveOrDeploy: () => mockNeedsSaveOrDeploy(),
}));

const SAMPLE_NQ: NamedQuery = {
  id: "nq1",
  model_id: "m-1",
  name: "top_cities",
  display_name: "Top Cities",
  description: null,
  display_folder: null,
  definition_sql: "SELECT city_name FROM modely",
  output_columns: [{ name: "city_name", type: "string" }],
  shape: "projection",
  row_cap: null,
  column_cap: null,
  certification_status: "draft",
  created_by: null,
  artifact: {
    id: "a1",
    target_id: "t1",
    physical_table_name: "nq_top_cities",
    target_schema: null,
    row_count: 42,
    status: "fresh",
    failure_reason: null,
    last_refresh_at: "2026-08-01T00:00:00Z",
    retired_at: null,
  },
  refresh_policy: null,
  created_at: "2026-01-01",
  updated_at: "2026-01-01",
};

function renderPanel(initialPath = "/p/proj-1/m/model-1") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 60_000 } },
  });
  render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={[initialPath]}>
          <Link to="/p/proj-1/m/model-1">Saved objects</Link>
          <Link to="/p/proj-1/m/model-1/query">SQL editor</Link>
          <Routes>
            <Route path="/p/:projectId/m/:modelId" element={<NamedSetsPanel />} />
            <Route path="/p/:projectId/m/:modelId/query" element={<QueryPanel />} />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
  return qc;
}

async function switchToNamedQueriesKind(user: ReturnType<typeof userEvent.setup>) {
  const kindSelector = await screen.findByTestId("kind-selector");
  await user.click(within(kindSelector).getByText("Named Queries"));
}

describe("NamedSetsPanel — Named Queries kind", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setReadOnly(false);
    modelMock.mockReset().mockResolvedValue({id: "model-1", deployed_version_id: "v1"});
    personasMock.mockReset().mockResolvedValue([]);
    catalogueMock.mockReset().mockResolvedValue({model_id: "model-1", deployed_version_id: "v1", named_queries: []});
    listSetsMock.mockReset();
    listSetsMock.mockResolvedValue([]);
    listNqMock.mockReset();
    listNqMock.mockResolvedValue([]);
    deleteNqMock.mockReset();
    deleteNqMock.mockResolvedValue(undefined);
    mockIsTenantAdmin.mockReset();
    mockIsTenantAdmin.mockReturnValue(true);
    mockNeedsSaveOrDeploy.mockReset();
    mockNeedsSaveOrDeploy.mockReturnValue(false);
  });

  it("kind selector offers MDX Named Sets, Named Lists and Named Queries", async () => {
    renderPanel();
    const kindSelector = await screen.findByTestId("kind-selector");
    expect(within(kindSelector).getByText("MDX Named Sets")).toBeTruthy();
    expect(within(kindSelector).getByText("Tessallite Named Lists")).toBeTruthy();
    expect(within(kindSelector).getByText("Named Queries")).toBeTruthy();
  });

  it("lists Named Queries with channel, health badges and refresh metadata", async () => {
    listNqMock.mockResolvedValue([SAMPLE_NQ]);
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);

    await waitFor(() => {
      expect(screen.getByText("Top Cities")).toBeTruthy();
    });
    expect(screen.getByText("@top_cities")).toBeTruthy();
    // Channel badge mirrors the Named List path badge.
    expect(screen.getByTestId("nq-channel-nq1").textContent).toBe(
      "SQL / JDBC / REST",
    );
    // Health badge + last refreshed + row count.
    expect(screen.getByTestId("nq-health-nq1").textContent).toBe("Fresh");
    expect(screen.getByText(/Last refreshed:/)).toBeTruthy();
    expect(screen.getByText(/42 rows/)).toBeTruthy();
  });

  it("shows an empty viewer catalogue until publication and removes it on withdrawal", async () => {
    useBuilderStore.getState().setReadOnly(true);
    const model = { id: "model-1", caller_can_author: false, deployed_version_id: null };
    modelMock.mockResolvedValue(model);
    personasMock.mockResolvedValue([{ id: "sales", automatic_selection_allowed: false }]);
    listNqMock.mockImplementation(async (_project, _model, scope) => scope
      ? [{ ...SAMPLE_NQ, display_name: "Published revenue", artifact: null }]
      : [SAMPLE_NQ]);
    const qc = renderPanel();
    await switchToNamedQueriesKind(userEvent.setup());
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", { personaId: "sales" }));
    expect(await screen.findByTestId("nq-none")).toBeVisible();
    expect(screen.queryByText("Could not load Named Queries.")).toBeNull();
    expect(screen.queryByText("Top Cities")).toBeNull();
    expect(screen.queryByText("Add Set")).toBeNull();
    expect(screen.queryByTestId("nq-definition-sql")).toBeNull();
    expect(listNqMock).not.toHaveBeenCalled();

    const refreshModel = () => act(async () => {
      await qc.invalidateQueries({ queryKey: ["models", "proj-1", "model-1"] });
    });
    modelMock.mockResolvedValue({ ...model, deployed_version_id: "v1" });
    await refreshModel();
    expect(await screen.findByText("Published revenue")).toBeVisible();
    expect(listNqMock).toHaveBeenCalledWith("proj-1", "model-1", expect.objectContaining({
      deployedVersionId: "v1", personaId: "sales", principalKey: expect.any(String),
    }));
    modelMock.mockResolvedValue(model);
    await refreshModel();
    expect(await screen.findByTestId("nq-none")).toBeVisible();
    expect(screen.queryByText("Published revenue")).toBeNull();
    modelMock.mockRejectedValue(new Error("Metadata unavailable"));
    await refreshModel();
    expect(await screen.findByText("Could not load Named Queries.")).toBeVisible();
    expect(screen.queryByTestId("nq-none")).toBeNull();
    expect(listNqMock).toHaveBeenCalledTimes(1);
  });

  it("hides viewer cards during a persona switch and after a refused return to a cached persona", async () => {
    useBuilderStore.getState().setReadOnly(true);
    personasMock.mockResolvedValue(["sales", "finance"].map(id => ({ id, automatic_selection_allowed: false })));
    let finishFinance!: (rows: NamedQuery[]) => void;
    const finance = new Promise<NamedQuery[]>(resolve => { finishFinance = resolve; });
    let salesAllowed = true;
    listNqMock.mockImplementation(async (_project, _model, scope) => {
      if (scope?.personaId === "finance") return finance;
      if (scope?.personaId === "sales" && salesAllowed) return [{ ...SAMPLE_NQ, display_name: "RevenueByRegion" }];
      throw new Error("Scope refused");
    });
    renderPanel();
    await switchToNamedQueriesKind(userEvent.setup());
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    const select = (personaId: string) => act(() =>
      useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", { personaId }));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "operand", {
      personaId: "buyer", factGroupId: "orders",
    }));
    select("sales");
    expect(await screen.findByText("RevenueByRegion")).toBeTruthy();
    select("finance");
    expect(screen.queryByText("RevenueByRegion")).toBeNull();
    await waitFor(() => expect(listNqMock).toHaveBeenCalledWith("proj-1", "model-1",
      expect.objectContaining({
        personaId: "finance", deployedVersionId: "v1", principalKey: expect.any(String),
        modelPersonas: { operand: "buyer" }, modelFactGroups: { operand: "orders" },
      })));
    expect(screen.queryByText("RevenueByRegion")).toBeNull();
    finishFinance([{ ...SAMPLE_NQ, id: "cost", display_name: "CostByDepartment" }]);
    expect(await screen.findByText("CostByDepartment")).toBeTruthy();
    salesAllowed = false;
    select("sales");
    expect(screen.queryByText("CostByDepartment")).toBeNull();
    expect(await screen.findByText("Could not load Named Queries.")).toBeTruthy();
    expect(screen.queryByText("RevenueByRegion")).toBeNull();
    expect(screen.queryByText("CostByDepartment")).toBeNull();
  });

  it("reports a Named Queries request failure without showing the empty state", async () => {
    listNqMock.mockRejectedValue(new Error("Catalogue unavailable"));
    renderPanel();
    await switchToNamedQueriesKind(userEvent.setup());

    expect(await screen.findByText("Could not load Named Queries.")).toBeTruthy();
    expect(screen.queryByTestId("nq-none")).toBeNull();
  });

  it("shows failed health with the server reason on the card", async () => {
    const failed: NamedQuery = {
      ...SAMPLE_NQ,
      artifact: {
        ...SAMPLE_NQ.artifact!,
        status: "failed",
        failure_reason: "ROW_CAP_EXCEEDED",
        last_refresh_at: null,
        row_count: null,
      },
    };
    listNqMock.mockResolvedValue([failed]);
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);

    await waitFor(() => {
      expect(screen.getByTestId("nq-health-nq1").textContent).toBe("Failed");
    });
    expect(screen.getByText(/ROW_CAP_EXCEEDED/)).toBeTruthy();
  });

  it("reports a failed latest refresh while the last successful result is still served", async () => {
    listNqMock.mockResolvedValue([{
      ...SAMPLE_NQ,
      artifact: { ...SAMPLE_NQ.artifact!, status: "fresh", failure_reason: "Source connection refused" },
    }]);
    renderPanel();

    await switchToNamedQueriesKind(userEvent.setup());

    expect(await screen.findByText(/The latest refresh failed\..*Source connection refused/)).toBeVisible();
    expect(screen.getByTestId("nq-health-nq1").textContent).toBe("Fresh");
  });

  it("shows the pending-deploy indicator when the model needs save or deploy", async () => {
    mockNeedsSaveOrDeploy.mockReturnValue(true);
    listNqMock.mockResolvedValue([SAMPLE_NQ]);
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);

    await waitFor(() => {
      expect(screen.getByTestId("nq-pending-deploy-nq1")).toBeTruthy();
    });
  });

  it("empty Named Queries list shows the kind empty state", async () => {
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);

    await waitFor(() => {
      expect(screen.getByTestId("nq-none")).toBeTruthy();
    });
    expect(screen.getByTestId("nq-none").textContent).toBe(
      "No Named Queries defined.",
    );
  });

  it("admin can delete; a non-admin modeller never sees the delete button", async () => {
    listNqMock.mockResolvedValue([SAMPLE_NQ]);
    mockIsTenantAdmin.mockReturnValue(false);
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);

    await waitFor(() => {
      expect(screen.getByText("Top Cities")).toBeTruthy();
    });
    expect(screen.getByText("Edit")).toBeTruthy();
    expect(screen.queryByText("Delete")).toBeNull();
  });

  it("removes a deleted Named Query from the SQL editor's published catalogue", async () => {
    let deleted = false;
    const otherQuery = { id: "nq2", name: "total_sales", sql_usable: true };
    listNqMock.mockImplementation(async () => deleted ? [] : [SAMPLE_NQ]);
    catalogueMock.mockImplementation(async () => ({
      model_id: "model-1",
      deployed_version_id: "v1",
      parameters: [],
      named_sets: [],
      named_queries: deleted ? [otherQuery] : [
        { id: SAMPLE_NQ.id, name: SAMPLE_NQ.name, sql_usable: true },
        otherQuery,
      ],
    }));
    deleteNqMock.mockImplementation(async () => { deleted = true; });
    renderPanel("/p/proj-1/m/model-1/query");
    const user = userEvent.setup();

    expect(await screen.findByText(SAMPLE_NQ.name)).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Saved objects" }));
    await switchToNamedQueriesKind(user);

    await waitFor(() => {
      expect(screen.getByText("Top Cities")).toBeTruthy();
    });
    await user.click(screen.getByText("Delete"));

    const confirmButton = await screen.findByText("Delete this Named Query?");
    const dialog = confirmButton.closest("[role=dialog]") as HTMLElement;
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText("No Named Queries defined.")).toBeVisible();
    expect(deleteNqMock).toHaveBeenCalledWith("proj-1", "model-1", "nq1");
    await user.click(await screen.findByRole("link", { name: "SQL editor" }));
    expect(await screen.findByText(otherQuery.name)).toBeVisible();
    await waitFor(() => {
      expect(screen.queryByText(SAMPLE_NQ.name)).not.toBeInTheDocument();
    });
  });

  it("Add on the Named Queries kind opens the create editor", async () => {
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByText("Add Named Query")).toBeTruthy();
    });
    expect(screen.getByTestId("nq-definition-sql")).toBeTruthy();
  });

  it("Edit opens the editor pre-filled with the saved definition", async () => {
    listNqMock.mockResolvedValue([SAMPLE_NQ]);
    renderPanel();
    const user = userEvent.setup();

    await switchToNamedQueriesKind(user);
    await waitFor(() => {
      expect(screen.getByText("Top Cities")).toBeTruthy();
    });
    await user.click(screen.getByText("Edit"));

    await waitFor(() => {
      expect(screen.getByText("Edit Named Query")).toBeTruthy();
    });
    const sql = screen.getByTestId("nq-definition-sql") as HTMLTextAreaElement;
    expect(sql.value).toBe("SELECT city_name FROM modely");
  });
  it("consumes declared catalogue IDs rather than captions and refuses an old delete confirmation", async () => {
    listNqMock.mockResolvedValue([SAMPLE_NQ, {...SAMPLE_NQ, id: "nq-other"}]);
    catalogueMock.mockImplementation(async (_model, scope) => ({model_id: "model-1", deployed_version_id: "v1",
      named_queries: scope.factGroupId === "sales" ? [{id: "nq1", name: "renamed_snapshot", sql_usable: true}] : []}));
    renderPanel();
    const user = userEvent.setup();
    await switchToNamedQueriesKind(user);
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    const cards = screen.getAllByText("Top Cities").map(label => label.closest(".MuiCard-root") as HTMLElement);
    await waitFor(() => expect(within(cards[0]).getByRole("button", {name: "Delete"})).not.toBeDisabled());
    expect(cards[1]).toHaveAttribute("aria-disabled", "true");
    expect(within(cards[1]).getByRole("button", {name: "Edit"})).toBeDisabled();
    await user.click(within(cards[0]).getByRole("button", {name: "Delete"}));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "cost"}));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", {name: "Delete"}));
    expect(deleteNqMock).not.toHaveBeenCalled();
    expect(catalogueMock).toHaveBeenCalledWith("model-1", expect.objectContaining({factGroupId: "sales", deployedVersionId: "v1", principalKey: expect.any(String)}));
  });

});
