import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import type { Dimension, HierarchyDetail } from "../../api/types";
import HierarchiesPanel from "./HierarchiesPanel";

const api = vi.hoisted(() => ({
  health: vi.fn(),
  get: vi.fn(),
  dimensions: vi.fn(),
  execute: vi.fn(),
  preview: vi.fn(),
}));

vi.mock("../../auth/useCanAuthorModel", () => ({ useCanAuthorModel: () => true }));

const detail: HierarchyDetail = {
  id: "hierarchy-1",
  model_id: "model-1",
  name: "Geography",
  type: "explicit",
  dimension_kind: "geo",
  description: null,
  calendar_type: null,
  fiscal_year_start_month: null,
  levels: [
    {
      id: "level-1",
      name: "Region",
      ordinal: 0,
      key_attribute: {
        id: "column-region",
        name: "region_column",
        table_id: "table-1",
        table_name: "sales_region",
        data_type: "string",
        source: "physical_column",
      },
      attributes: [],
      description: "Sales region",
      time_unit: null,
      allowed_time_calcs: [],
    },
  ],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const dimensions: Dimension[] = [{
  id: "dimension-region",
  name: "region",
  display_name: "Region",
  description: null,
  source_column_id: "column-region",
  source_column_name: "region_code",
  source_table_id: "table-1",
  source_table_alias: "sales_region",
  source_table_display_name: "Sales Region",
  user_defined_attribute_id: null,
  user_defined_attribute_name: null,
  is_time_dim: false,
  time_grain: null,
  redundant_partner: null,
}];

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useHierarchies: () => ({
    data: [{
      id: "hierarchy-1",
      name: "Geography",
      type: "explicit",
      level_names: ["Region"],
    }],
    isLoading: false,
  }),
  useHierarchy: (_projectId: string, _modelId: string, id: string) => ({
    data: id ? detail : null,
    isLoading: false,
  }),
  useSources: () => ({ data: [], isLoading: false }),
  useAllModelTables: () => ({ data: [], isLoading: false }),
  useMeasures: () => ({ data: [], isLoading: false }),
  useTableAttributes: () => ({ data: [], isLoading: false }),
  useDimensions: () => ({ data: dimensions, isLoading: false }),
  useModel: () => ({ data: { id: "model-1", slug: "modely", deployed_version_id: "deploy-1" }, isLoading: false, error: null }),
  usePersonas: () => ({ data: [], isLoading: false }),
}));

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  hierarchiesApi: {
    health: (...args: unknown[]) => api.health(...args),
    get: (...args: unknown[]) => api.get(...args),
    update: vi.fn(),
    create: vi.fn(),
    delete: vi.fn(),
    createLevel: vi.fn(),
    listLevels: vi.fn().mockResolvedValue([]),
    updateLevel: vi.fn(),
    deleteLevel: vi.fn(),
    reorderLevels: vi.fn(),
    generateDate: vi.fn(),
    generateSegment: vi.fn(),
    listUnassignedDates: vi.fn().mockResolvedValue([]),
    createDateIntelligence: vi.fn(),
    preview: (...args: unknown[]) => api.preview(...args),
  },
  dimensionsApi: { list: (...args: unknown[]) => api.dimensions(...args) },
  modelSettingsApi: { list: vi.fn().mockResolvedValue({ items: [] }) },
  queryRouterApiClient: { execute: (...args: unknown[]) => api.execute(...args) },
}));

vi.mock("../Builder/emitDrawerHistory", () => ({
  recordCreate: vi.fn(),
  recordUpdate: vi.fn(),
  recordDelete: vi.fn(),
}));

vi.mock("../Confirm", () => ({ useConfirm: () => vi.fn().mockResolvedValue(true) }));

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={queryClient}>
        <I18nContext.Provider value={en}>
          <Routes>
            <Route path="/projects/:projectId/models/:modelId" element={<HierarchiesPanel />} />
          </Routes>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("HierarchiesPanel tree review", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.health.mockResolvedValue([]);
    api.get.mockResolvedValue(detail);
    api.dimensions.mockResolvedValue(dimensions);
    api.execute.mockResolvedValue({
      rows: [{ leaf_node: "EMEA", sample_count: 2 }], columns: [], route_type: "source",
      aggregate_id: null, executed_deployed_version_id: "deploy-1",
    });
  });

  it("opens the governed tree directly and retires the legacy reviewer UI", async () => {
    // Bug-13037: one clear review path, with the shared backend API retained.
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByText("Geography"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    expect(screen.queryByRole("tab", { name: /legacy/i })).toBeNull();
    expect(screen.queryByRole("textbox", { name: "Filter by parent key" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Run tree preview" }));
    expect(await screen.findByRole("tree", { name: "Hierarchy tree for Geography" })).toBeVisible();
    expect(api.execute).toHaveBeenCalledTimes(1);
    expect(api.preview).not.toHaveBeenCalled();
  });

  it("keeps a successful empty sample distinct from unavailable metadata", async () => {
    api.execute.mockResolvedValue({ rows: [], columns: [], executed_deployed_version_id: "deploy-1" });
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByText("Geography"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Run tree preview" }));
    expect(await screen.findByText(en["hierarchyTree.empty"])).toBeVisible();
    expect(screen.queryByText(en["hierarchyTree.errors.level_not_published"])).toBeNull();
    expect(api.preview).not.toHaveBeenCalled();
  });
});
