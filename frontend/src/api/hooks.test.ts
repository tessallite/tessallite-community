// @vitest-environment jsdom
import { describe, it, expect, vi, afterEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";

vi.mock("./client", () => ({
  authApi: { me: vi.fn(() => Promise.resolve({ id: "u-1" })) },
  factGroupsApi: { list: vi.fn(() => Promise.resolve([{ id: "g-1", name: "Sales" }, { id: "g-2", name: "Budget" }])) },
  tenantsApi: {
    me: vi.fn(() => Promise.resolve({ id: "t-1", slug: "acme", name: "Acme Corp" })),
  },
  projectsApi: {
    list: vi.fn(() =>
      Promise.resolve([{ id: "p-1", name: "Project 1" }]),
    ),
    get: vi.fn((id: string) =>
      Promise.resolve({ id, name: "Project 1" }),
    ),
  },
  connectionsApi: {
    list: vi.fn(() => Promise.resolve([{ id: "c-1", name: "pg-main" }])),
  },
  modelsApi: {
    list: vi.fn(() =>
      Promise.resolve([{ id: "m-1", name: "Model X" }]),
    ),
    get: vi.fn((_p: string, id: string) =>
      Promise.resolve({ id, name: "Model X", deployed_version_id: "version-1", caller_can_author: true }),
    ),
  },
  sourcesApi: {
    list: vi.fn(() => Promise.resolve([{ id: "s-1", name: "sales" }])),
  },
  fieldCompatibilityApi: {
    surface: vi.fn(),
    get: vi.fn(() =>
      Promise.resolve({
        model_id: "m-1",
        version_id: "v-1",
        generated_at: "2026-06-14T00:00:00Z",
        status: "compatible",
        measures: {},
        multi_measure: null,
      }),
    ),
  },
  aggregatesApi: {},
  aiOptimizerApi: {
    listRuns: vi.fn((_modelId?: string) =>
      Promise.resolve([{ id: "run-1", status: "completed" }]),
    ),
  },
  aiSchedulerApi: {},
  dataTagsApi: {},
  dimensionsApi: {},
  downstreamAssetsApi: {},
  hierarchiesApi: {
    listWithLevels: vi.fn(() => Promise.resolve([])),
    listLevels: vi.fn(() => Promise.resolve([])),
  },
  impactScanApi: {},
  joinsApi: {},
  llmConfigsApi: {},
  logsApi: {},
  measuresApi: {},
  modelTablesApi: {
    listWithAttributes: vi.fn(() => Promise.resolve([])),
  },
  optimizerApiClient: { getSourceStatistics: vi.fn() },
  personasApi: { list: vi.fn(() => Promise.resolve([{ id: "persona-1", name: "Analyst", automatic_selection_allowed: true }])) },
  namedQueriesApi: {
    list: vi.fn(() =>
      Promise.resolve([
        {
          id: "nq-1",
          model_id: "m-1",
          name: "top_cities",
          display_name: null,
          description: null,
          display_folder: null,
          definition_sql: "SELECT city_name FROM modely",
          output_columns: null,
          shape: "projection",
          row_cap: null,
          column_cap: null,
          certification_status: "draft",
          created_by: null,
          artifact: null,
          refresh_policy: null,
          created_at: "2026-01-01",
          updated_at: "2026-01-01",
        },
      ]),
    ),
  },
  projectSettingsApi: {
    list: vi.fn(() =>
      Promise.resolve([
        { key: "named_query.max_rows", effective_value: 100000 },
        { key: "named_query.max_columns", effective_value: 200 },
      ]),
    ),
  },
  kpisApi: { list: vi.fn(() => Promise.resolve([])), evaluateBatch: vi.fn() },
  pocketsApi: {},
  rowSecurityApi: {},
  tableAttributesApi: { list: vi.fn(() => Promise.resolve([])) },
  targetsApi: {},
  userDefinedAttributesApi: {},
}));

import {
  useBuilderWorkingScope,
  useTenantMe,
  useKpis,
  useKpiBatchEvaluation,
  useProjects,
  useProject,
  useConnections,
  useModels,
  useModel,
  useSources,
  useAllModelTables,
  useCanvasTableAttributes,
  useFieldCompatibility,
  useFieldSurface,
  useTargetAvailability,
  useAIOptimizerRuns,
  useModelSourceStatistics,
  useNamedQueries,
  useNamedQueryCaps,
  useHierarchiesWithLevels,
  useCompositeOperandDiscovery,
  useSavedLibraryScope,
} from "./hooks";
import { authApi, factGroupsApi, personasApi, modelsApi, aiOptimizerApi, optimizerApiClient, fieldCompatibilityApi, modelTablesApi, hierarchiesApi, kpisApi, tableAttributesApi } from "./client";

import { useBuilderStore, workingModelKey } from "../store/builderStore";

function createWrapper() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client: qc }, children);
}

describe("governed field-surface cache ownership", () => {
  afterEach(() => vi.mocked(fieldCompatibilityApi.surface).mockReset());
  it("does not show an old group response after a switch; version and foreign choices are separate requests", async () => {
    let finishOld!: (value: any) => void;
    const old = new Promise<any>((resolve) => { finishOld = resolve; });
    vi.mocked(fieldCompatibilityApi.surface)
      .mockImplementationOnce(() => old)
      .mockResolvedValueOnce({ fact_group_id: "b" } as any)
      .mockResolvedValueOnce({ fact_group_id: "b", deployed_version_id: "v2" } as any)
      .mockResolvedValueOnce({ fact_group_id: "b", deployed_version_id: "v2", foreign: "other" } as any);
    const { result, rerender } = renderHook((scope) => useFieldSurface("p", "m", scope), {
      initialProps: { principalKey: "user", factGroupId: "a", deployedVersionId: "v1", modelFactGroups: {} as Record<string, string> },
      wrapper: createWrapper(),
    });
    await waitFor(() => expect(fieldCompatibilityApi.surface).toHaveBeenCalled());
    rerender({ principalKey: "user", factGroupId: "b", deployedVersionId: "v1", modelFactGroups: {} });
    await waitFor(() => expect(result.current.data?.fact_group_id).toBe("b"));
    finishOld({ fact_group_id: "a" });
    await waitFor(() => expect(result.current.data?.fact_group_id).toBe("b"));
    rerender({ principalKey: "user", factGroupId: "b", deployedVersionId: "v2", modelFactGroups: {} });
    await waitFor(() => expect(result.current.data?.deployed_version_id).toBe("v2"));
    rerender({ principalKey: "user", factGroupId: "b", deployedVersionId: "v2", modelFactGroups: { foreign: "other" } });
    await waitFor(() => expect(fieldCompatibilityApi.surface).toHaveBeenLastCalledWith("p", "m",
      { principalKey: "user", factGroupId: "b", deployedVersionId: "v2", modelFactGroups: { foreign: "other" } }, expect.any(AbortSignal)));
    vi.mocked(fieldCompatibilityApi.surface).mockResolvedValueOnce({ fact_group_id: "b", deployed_version_id: "v2" } as any);
    rerender({ principalKey: "other-user", factGroupId: "b", deployedVersionId: "v2", modelFactGroups: { foreign: "other" } });
    await waitFor(() => expect(fieldCompatibilityApi.surface).toHaveBeenLastCalledWith("p", "m",
      { principalKey: "other-user", factGroupId: "b", deployedVersionId: "v2", modelFactGroups: { foreign: "other" } }, expect.any(AbortSignal)));
  });

  it("missing deployment and failed fetch never supply an unrestricted verdict", async () => {
    vi.mocked(fieldCompatibilityApi.surface).mockRejectedValue(new Error("surface unavailable"));
    const { result, rerender } = renderHook((version: string | null) => useFieldSurface("p", "m", { deployedVersionId: version, principalKey: "user" }), {
      initialProps: null as string | null, wrapper: createWrapper(),
    });
    expect(result.current.data).toBeUndefined();
    expect(fieldCompatibilityApi.surface).not.toHaveBeenCalled();
    rerender("v1");
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
  });
});

describe("session teardown", () => {
  afterEach(() => vi.mocked(hierarchiesApi.listWithLevels).mockClear());
  it("does not repopulate hierarchy caches after session teardown cancels a pending response", async () => {
    let finish!: (value: any) => void;
    const response = new Promise<any>((resolve) => { finish = resolve; });
    vi.mocked(hierarchiesApi.listWithLevels).mockReturnValueOnce(response);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      React.createElement(QueryClientProvider, { client: queryClient }, children);
    const view = renderHook(() => useHierarchiesWithLevels("p-1", "m-1"), { wrapper });
    expect(queryClient.isFetching()).toBe(1);
    act(() => queryClient.clear());
    view.unmount();
    await act(async () => {
      finish([{ id: "private-hierarchy", levels: [{ id: "private-level", name: "Private field" }] }]);
      await response;
    });
    expect(queryClient.getQueryCache().getAll()).toEqual([]);
  });
});

describe("React Query hooks", () => {
  describe("useTenantMe", () => {
    it("fetches current tenant", async () => {
      const { result } = renderHook(() => useTenantMe(), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toEqual({
        id: "t-1",
        slug: "acme",
        name: "Acme Corp",
      });
    });
  });

  describe("useProjects", () => {
    it("fetches project list", async () => {
      const { result } = renderHook(() => useProjects(), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toHaveLength(1);
      expect(result.current.data![0].name).toBe("Project 1");
    });
  });

  describe("useProject", () => {
    it("fetches a single project by ID", async () => {
      const { result } = renderHook(() => useProject("p-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data!.id).toBe("p-1");
    });

    it("is disabled when projectId is empty", () => {
      const { result } = renderHook(() => useProject(""), {
        wrapper: createWrapper(),
      });
      expect(result.current.fetchStatus).toBe("idle");
    });
  });

  describe("useConnections", () => {
    it("fetches connections for a project", async () => {
      const { result } = renderHook(() => useConnections("p-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toHaveLength(1);
    });

    it("is disabled when projectId is empty", () => {
      const { result } = renderHook(() => useConnections(""), {
        wrapper: createWrapper(),
      });
      expect(result.current.fetchStatus).toBe("idle");
    });
  });

  describe("useModels", () => {
    it("fetches models for a project", async () => {
      const { result } = renderHook(() => useModels("p-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data![0].name).toBe("Model X");
    });
  });

  describe("useModel", () => {
    it("fetches a single model", async () => {
      const { result } = renderHook(() => useModel("p-1", "m-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data!.id).toBe("m-1");
    });

    it("is disabled when modelId is empty", () => {
      const { result } = renderHook(() => useModel("p-1", ""), {
        wrapper: createWrapper(),
      });
      expect(result.current.fetchStatus).toBe("idle");
    });

    it("is disabled when projectId is empty", () => {
      const { result } = renderHook(() => useModel("", "m-1"), {
        wrapper: createWrapper(),
      });
      expect(result.current.fetchStatus).toBe("idle");
    });
  });

  describe("useSources", () => {
    it("fetches sources for a model", async () => {
      const { result } = renderHook(() => useSources("p-1", "m-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toHaveLength(1);
    });

    it("is disabled when both IDs are empty", () => {
      const { result } = renderHook(() => useSources("", ""), {
        wrapper: createWrapper(),
      });
      expect(result.current.fetchStatus).toBe("idle");
    });
  });

  describe("useAllModelTables", () => {
    it("does not fetch or surface cached draft tables for a model viewer", async () => {
      vi.mocked(modelsApi.get).mockResolvedValueOnce({ id: "m-1", caller_can_author: false } as never);
      vi.mocked(modelTablesApi.listWithAttributes).mockClear();
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      queryClient.setQueryData(["allModelTables", "p-1", "m-1", ["source-1"]], [
        { table: { id: "private-draft" }, attributes: [] },
      ]);
      const wrapper = ({ children }: { children: React.ReactNode }) =>
        React.createElement(QueryClientProvider, { client: queryClient }, children);

      const { result } = renderHook(() => useAllModelTables("p-1", "m-1", ["source-1"]), { wrapper });
      await waitFor(() => expect(queryClient.isFetching()).toBe(0));
      expect(result.current.data).toBeUndefined();
      expect(modelTablesApi.listWithAttributes).not.toHaveBeenCalled();
    });

    it("uses one model-scoped batch request and hydrates attribute caches (Bug-9158)", async () => {
      const table = {
        id: "table-1",
        model_id: "m-1",
        source_id: "source-1",
        table_type: "dim_detail",
        physical_name: "public.customers",
        alias: "customers",
        display_name: "Customers",
        row_count_estimate: null,
        last_stats_at: null,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      };
      const attributes = [{
        kind: "physical" as const,
        id: "column-1",
        table_id: "table-1",
        name: "customer_id",
        data_type: "uuid",
        is_user_defined: false,
        validated: null,
        validation_error: null,
      }];
      vi.mocked(modelTablesApi.listWithAttributes).mockResolvedValueOnce([
        { table, attributes },
      ]);
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const wrapper = ({ children }: { children: React.ReactNode }) =>
        React.createElement(QueryClientProvider, { client: queryClient }, children);

      const { result, rerender } = renderHook(
        (sources: string[]) => useAllModelTables("p-1", "m-1", sources),
        { wrapper, initialProps: ["source-1"] },
      );

      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(modelTablesApi.listWithAttributes).toHaveBeenCalledTimes(1);
      expect(modelTablesApi.listWithAttributes).toHaveBeenCalledWith("p-1", "m-1");
      expect(result.current.data).toEqual([table]);
      expect(queryClient.getQueryData([
        "allModelTables", "p-1", "m-1", ["source-1"],
      ])).toEqual([{ table, attributes }]);
      expect(queryClient.getQueryData([
        "tableAttributes", "p-1", "m-1", "table-1",
      ])).toEqual(attributes);
      vi.mocked(modelTablesApi.listWithAttributes).mockResolvedValueOnce([]);
      rerender(["source-1", "source-2"]);
      expect(result.current.isLoading).toBe(false);
      expect(result.current.data).toEqual([table]);
      await waitFor(() => expect(result.current.data).toEqual([]));
      rerender([]);
      expect(result.current.data).toBeUndefined();
    });
  });

  describe("useCanvasTableAttributes", () => {
    // Bug-8196: every canvas card holds its own attributes query. A model-wide
    // invalidation (a join added) or a window refocus refetches all of them at
    // once; they must share one batch request, not send one per table.
    it("refetches every card's attributes through one shared batch request", async () => {
      const ids = ["t-1", "t-2", "t-3", "t-4", "t-5"];
      const rows = ids.map((id) => ({
        table: { id } as never,
        attributes: [{ kind: "physical" as const, id: `${id}-c`, table_id: id, name: "c", data_type: "int", is_user_defined: false, validated: null, validation_error: null }],
      }));
      vi.mocked(modelTablesApi.listWithAttributes).mockReset().mockResolvedValue(rows as never);
      vi.mocked(tableAttributesApi.list).mockClear();
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      queryClient.setQueryData(["models", "p-1", "m-1"], { caller_can_author: true });
      const wrapper = ({ children }: { children: React.ReactNode }) =>
        React.createElement(QueryClientProvider, { client: queryClient }, children);

      const { result } = renderHook(() => ({
        catalogue: useAllModelTables("p-1", "m-1", ["source-1"]),
        cards: ids.map((id) => useCanvasTableAttributes("p-1", "m-1", id)),
      }), { wrapper });
      await waitFor(() => expect(result.current.cards.every((card) => card.isSuccess)).toBe(true));
      expect(result.current.cards[2].data).toEqual(rows[2].attributes);
      const opened = vi.mocked(modelTablesApi.listWithAttributes).mock.calls.length;
      expect(opened).toBeLessThanOrEqual(2);

      await act(async () => {
        await queryClient.invalidateQueries({ queryKey: ["tableAttributes", "p-1", "m-1"] });
        await queryClient.invalidateQueries({ queryKey: ["allModelTables", "p-1", "m-1"] });
      });
      await waitFor(() => expect(result.current.cards.every((card) => !card.isFetching)).toBe(true));
      expect(vi.mocked(modelTablesApi.listWithAttributes).mock.calls.length - opened).toBeLessThanOrEqual(2);
      expect(tableAttributesApi.list).not.toHaveBeenCalled();
    });
  });

  it("Bug-9158 opens a model without per-hierarchy level requests", async () => {
    const rows = [
      { id: "h-1", model_id: "m-1", name: "Date", type: "explicit", dimension_kind: "time", description: null, calendar_type: null, fiscal_year_start_month: null, levels: [{ id: "l-1", name: "Year", ordinal: 0, key_attribute: { id: "a-1", name: "year", table_id: "t-1", table_name: "dates", data_type: "int", source: "physical_column" }, attributes: [], description: null, time_unit: "year", allowed_time_calcs: [] }], created_at: "2026-01-01", updated_at: "2026-01-01" },
      { id: "h-2", model_id: "m-1", name: "Geo", type: "explicit", dimension_kind: "geo", description: null, calendar_type: null, fiscal_year_start_month: null, levels: [], created_at: "2026-01-01", updated_at: "2026-01-01" },
    ];
    vi.mocked(hierarchiesApi.listWithLevels).mockResolvedValueOnce(rows as never);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      React.createElement(QueryClientProvider, { client: queryClient }, children);
    const { result, rerender } = renderHook(() => useHierarchiesWithLevels("p-1", "m-1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const settled = result.current;
    rerender();
    expect(result.current).toBe(settled);
    expect(hierarchiesApi.listWithLevels).toHaveBeenCalledTimes(1);
    expect(hierarchiesApi.listLevels).not.toHaveBeenCalled();
    expect(result.current.data?.[0].levels).toHaveLength(1);
    expect(queryClient.getQueryData(["hierarchyLevels", "p-1", "m-1", "h-1"]))
      .toEqual(rows[0].levels);
  });

  describe("useFieldCompatibility", () => {
    afterEach(() => {
      vi.mocked(fieldCompatibilityApi.get).mockClear();
    });

    it("requests selected measures and all candidate dimensions for persona-scoped evaluation", async () => {
      const { result } = renderHook(
        () => useFieldCompatibility(
          "p-1",
          "m-1",
          "persona-1",
          ["measure-b", "measure-a", "measure-a"],
          ["dim-z", "dim-a", "dim-a"],
          undefined,
          ["dim-z", "dim-z"],
          ["dim-filter"],
        ),
        { wrapper: createWrapper() },
      );

      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(fieldCompatibilityApi.get).toHaveBeenCalledWith(
        "p-1",
        "m-1",
        expect.objectContaining({
          personaId: "persona-1",
          measureIds: ["measure-a", "measure-b"],
          dimensionIds: ["dim-a", "dim-z"],
          contextDimensionIds: ["dim-z"],
          filterDimensionIds: ["dim-filter"],
        }),
      );
    });

    it("is disabled until at least one real measure is selected", () => {
      const { result } = renderHook(
        () => useFieldCompatibility("p-1", "m-1", null, [], ["dim-a"]),
        { wrapper: createWrapper() },
      );
      expect(result.current.fetchStatus).toBe("idle");
    });

    it("asks again when the selected context changes with the same candidates", async () => {
      const { result, rerender } = renderHook(
        ({ context }) => useFieldCompatibility("p", "m", null, ["measure"], ["a", "b"], undefined, context),
        { wrapper: createWrapper(), initialProps: { context: ["a"] } },
      );
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      rerender({ context: ["b"] });
      await waitFor(() => expect(fieldCompatibilityApi.get).toHaveBeenLastCalledWith(
        "p", "m", expect.objectContaining({ contextDimensionIds: ["b"] }),
      ));
    });

    it("requests a fresh verdict when an execution filter activates with unchanged candidates", async () => {
      const { result, rerender } = renderHook(
        ({ filters }) => useFieldCompatibility("p", "m", null, ["measure"], ["a", "b"], undefined, ["a"], filters),
        { wrapper: createWrapper(), initialProps: { filters: [] as string[] } },
      );
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      const calls = vi.mocked(fieldCompatibilityApi.get).mock.calls.length;
      rerender({ filters: ["b"] });
      await waitFor(() => expect(fieldCompatibilityApi.get).toHaveBeenCalledTimes(calls + 1));
      expect(fieldCompatibilityApi.get).toHaveBeenLastCalledWith(
        "p", "m", expect.objectContaining({ contextDimensionIds: ["a"], filterDimensionIds: ["b"] }),
      );
    });
  });

  // F-030-06: a caller that lacks a tenant id in scope (ModelHealthPanel passes
  // "") must still surface AI optimiser runs by falling back to the persisted
  // auth-context tenant id, instead of silently disabling the query.
  // Bug-6558: tenant_id is resolved from the JWT server-side; the API call
  // only sends model_id.
  describe("useAIOptimizerRuns", () => {
    afterEach(() => {
      window.localStorage.clear();
      vi.mocked(aiOptimizerApi.listRuns).mockClear();
    });

    it("does not request AI history without model authoring access", () => {
      renderHook(() => useAIOptimizerRuns("acme", "m-1", false), { wrapper: createWrapper() });
      expect(aiOptimizerApi.listRuns).not.toHaveBeenCalled();
    });

    it("fetches with an explicit tenant id", async () => {
      const { result } = renderHook(() => useAIOptimizerRuns("acme", "m-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toHaveLength(1);
      expect(aiOptimizerApi.listRuns).toHaveBeenCalledWith("m-1");
    });

    it("falls back to the persisted tenant id when the caller passes an empty string", async () => {
      window.localStorage.setItem("tenant_id", "acme");
      const { result } = renderHook(() => useAIOptimizerRuns("", "m-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toHaveLength(1);
      expect(aiOptimizerApi.listRuns).toHaveBeenCalledWith("m-1");
    });

    it("stays disabled when neither the caller nor localStorage has a tenant id", () => {
      const { result } = renderHook(() => useAIOptimizerRuns("", "m-1"), {
        wrapper: createWrapper(),
      });
      expect(result.current.fetchStatus).toBe("idle");
    });
  });

  describe("useNamedQueries", () => {
    it("fetches the Named Query list", async () => {
      const { result } = renderHook(() => useNamedQueries("p-1", "m-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.data).toHaveLength(1));
      expect(result.current.data[0].name).toBe("top_cities");
    });

    it("memoises the joined data and the wrapper object (Bug-100 ref stability)", async () => {
      const { result, rerender } = renderHook(() => useNamedQueries("p-1", "m-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.data).toHaveLength(1));

      const dataRef = result.current.data;
      const wrapperRef = result.current;
      rerender();

      // Neither the data array nor the wrapper object is re-created on a
      // no-op render — consumers keying useMemo on them stay stable.
      expect(result.current.data).toBe(dataRef);
      expect(result.current).toBe(wrapperRef);
    });
  });

  describe("useNamedQueryCaps", () => {
    it("derives the effective system caps from project settings", async () => {
      const { result } = renderHook(() => useNamedQueryCaps("p-1"), {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      expect(result.current.maxRows).toBe(100000);
      expect(result.current.maxColumns).toBe(200);
    });
  });
});

describe("scoped evaluation cache ownership", () => {
  afterEach(() => { vi.mocked(kpisApi.evaluateBatch).mockReset(); vi.mocked(kpisApi.list).mockClear(); });
  it("does not surface old KPI values after group, operand, deployment or principal changes", async () => {
    let finishOld!: (value: any) => void;
    vi.mocked(kpisApi.evaluateBatch).mockImplementationOnce(() => new Promise((resolve) => { finishOld = resolve; }))
      .mockResolvedValue({ results: [{ kpi_id: "k", value: 42 }] } as any);
    const initial = { principalKey: "u", deployedVersionId: "v1", factGroupId: "a", modelFactGroups: {} as Record<string,string> };
    const { result, rerender } = renderHook((scope) => {
      const list = useKpis("p", "m", "persona", true, scope);
      const values = useKpiBatchEvaluation("p", "m", ["k"], true, "persona", scope);
      return { list, values };
    }, { initialProps: initial, wrapper: createWrapper() });
    await waitFor(() => expect(kpisApi.evaluateBatch).toHaveBeenCalledWith("p", "m", { kpi_ids: ["k"] }, "persona", initial));
    const changed = { ...initial, factGroupId: "b" };
    rerender(changed);
    await waitFor(() => expect(result.current.values.data?.results[0].value).toBe(42));
    finishOld({ results: [{ kpi_id: "k", value: 999 }] });
    await waitFor(() => expect(result.current.values.data?.results[0].value).toBe(42));
    for (const scope of [{ ...changed, deployedVersionId: "v2" },
      { ...changed, modelFactGroups: { foreign: "fg" } }, { ...changed, principalKey: "other" }]) {
      rerender(scope);
      await waitFor(() => expect(kpisApi.evaluateBatch).toHaveBeenLastCalledWith("p", "m", { kpi_ids: ["k"] }, "persona", scope));
      expect(kpisApi.list).toHaveBeenLastCalledWith("p", "m", "persona", true, scope);
    }
  });
  it("does not fetch a scoped evaluation before principal and deployment ownership exist", () => {
    const { result } = renderHook(() => useKpiBatchEvaluation("p", "m", ["k"], true, "persona",
      { factGroupId: "g", principalKey: null, deployedVersionId: null }), { wrapper: createWrapper() });
    expect(kpisApi.evaluateBatch).not.toHaveBeenCalled();
    expect(result.current.data).toBeUndefined();
  });
});

describe("builder working scope uses the existing selection owner", () => {
  afterEach(() => {
    act(() => useBuilderStore.getState().reset());
    vi.mocked(authApi.me).mockReset().mockResolvedValue({ id: "u-1" } as any);
    vi.mocked(factGroupsApi.list).mockReset().mockResolvedValue([{ id: "g-1" }, { id: "g-2" }] as any);
    vi.mocked(personasApi.list).mockReset().mockResolvedValue([{ id: "persona-1", automatic_selection_allowed: true }] as any);
    localStorage.removeItem("session_expires_at");
  });

  it("shares home choices across mounted hosts and forwards independent operand choices", async () => {
    useBuilderStore.getState().reset();
    const { result } = renderHook(() => ({
      canvas: useBuilderWorkingScope("p", "m"),
      query: useBuilderWorkingScope("p", "m", ["other"]),
    }), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.query.ready).toBe(true));
    act(() => {
      result.current.canvas.setPersonaId("persona-1");
      result.current.canvas.setFactGroupId("g-1");
      result.current.query.setModelFactGroups({ other: "g-2" });
    });
    expect(result.current.query.personaId).toBe("persona-1");
    expect(result.current.query.request).toEqual({
      fact_group_id: "g-1", model_fact_groups: { other: "g-2" },
    });
    expect(result.current.canvas.factGroupId).toBe("g-1");
    expect(result.current.query.scope.deployedVersionId).toBe("version-1");
    act(() => result.current.canvas.setFactGroupId(null));
    expect(result.current.query.request).not.toHaveProperty("fact_group_id");
    expect(result.current.query.request.model_fact_groups).toEqual({ other: "g-2" });
  });

  it("retains a removed group as invalid, blocks query hooks, and restores only its own model choice", async () => {
    const { result, rerender } = renderHook(({ model }) => {
      const working = useBuilderWorkingScope("p", model);
      const kpis = useKpis("p", model, working.personaId, true,
        { ...working.scope, principalKey: working.ready ? working.scope.principalKey : null });
      return { working, kpis };
    }, { initialProps: { model: "m" }, wrapper: createWrapper() });
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    act(() => result.current.working.setFactGroupId("removed"));
    await waitFor(() => expect(result.current.working.ready).toBe(false));
    expect(result.current.working.request.fact_group_id).toBe("removed");
    const calls = vi.mocked(kpisApi.list).mock.calls.length;
    rerender({ model: "other" });
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    expect(result.current.working.factGroupId).toBeNull();
    rerender({ model: "m" });
    await waitFor(() => expect(result.current.working.ready).toBe(false));
    expect(result.current.working.factGroupId).toBe("removed");
    expect(vi.mocked(kpisApi.list).mock.calls.slice(calls).some((call) =>
      call[4]?.factGroupId === "removed")).toBe(false);
    expect(useBuilderStore.getState().workingSelections[workingModelKey("p", "m")].factGroupId).toBe("removed");
  });

  it("uses the audience-aware resolver verdict for Automatic while retaining the complete preview list", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, _m, options) => (
      options?.forAudience
        ? [{ id: "technical", automatic_selection_allowed: true }]
        : [
            { id: "technical", automatic_selection_allowed: false },
            { id: "authoring-only", automatic_selection_allowed: false },
          ]
    ) as never);
    const { result } = renderHook(() => useBuilderWorkingScope("p", "m", [], false), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.personas.data?.map((p) => p.id)).toEqual(["technical", "authoring-only"]);
    expect(personasApi.list).toHaveBeenCalledWith("p", "m", expect.objectContaining({ forAudience: false }));
    expect(personasApi.list).toHaveBeenCalledWith("p", "m", expect.objectContaining({ forAudience: true }));
  });

  it("allows unrestricted Automatic when the audience-aware resolver returns an empty successful list", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, _m, options) => (
      options?.forAudience
        ? []
        : [{ id: "authoring-only", automatic_selection_allowed: false }]
    ) as never);
    const { result } = renderHook(() => useBuilderWorkingScope("p", "m", [], false), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.personas.data?.map((p) => p.id)).toEqual(["authoring-only"]);
  });

  it("blocks Automatic when the audience-aware resolver refuses it, without blocking an explicit preview choice", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, _m, options) => (
      options?.forAudience
        ? [{ id: "technical", automatic_selection_allowed: false }]
        : [{ id: "technical", automatic_selection_allowed: false }, { id: "authoring-only", automatic_selection_allowed: false }]
    ) as never);
    const { result } = renderHook(() => useBuilderWorkingScope("p", "m", [], false), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.personas.data?.length).toBe(2));
    expect(result.current.ready).toBe(false);
    act(() => result.current.setPersonaId("authoring-only"));
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.request).not.toHaveProperty("model_personas");
  });

  it("failed choice metadata never turns an explicit group into automatic", async () => {
    vi.mocked(factGroupsApi.list).mockRejectedValue(new Error("metadata down"));
    const { result } = renderHook(() => useBuilderWorkingScope("p", "m"), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.groups.isError).toBe(true));
    act(() => result.current.setFactGroupId("g-1"));
    expect(result.current.ready).toBe(false);
    expect(result.current.request.fact_group_id).toBe("g-1");
  });
});
describe("operand deployment cache identity", () => {
  it("keys operand-scoped surfaces by operand deployment without holding readiness or changing the request scope", async () => {
    useBuilderStore.getState().reset();
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    const wrapper = ({children}: {children: React.ReactNode}) => React.createElement(QueryClientProvider, {client}, children);
    let operandVersion: string | null = null;
    let answerOperand!: () => void;
    const operandAnswered = new Promise<void>((resolve) => { answerOperand = resolve; });
    vi.mocked(modelsApi.get).mockImplementation(async (_p, id) => {
      if (id !== "other") return {id, deployed_version_id: "version-1"} as any;
      await operandAnswered;
      return {id, deployed_version_id: operandVersion} as any;
    });
    try {
      const {result} = renderHook(() => useBuilderWorkingScope("p", "m", ["other"]), {wrapper});
      // The operand's metadata is still pending: the home scope alone decides.
      await waitFor(() => expect(result.current.ready).toBe(true));
      expect(result.current.loading).toBe(false);
      act(() => useBuilderStore.getState().setWorkingSelection("p", "other", {personaId: "planner"}));
      expect(result.current.request).toEqual({model_personas: {other: "planner"}});
      const requestKey = result.current.contextKey;
      const pendingRevision = result.current.scope.principalKey;

      operandVersion = "version-a";
      await act(async () => { answerOperand(); });
      await waitFor(() => expect(result.current.scope.principalKey).not.toBe(pendingRevision));
      const deployedRevision = result.current.scope.principalKey;
      expect(result.current.contextKey).toBe(requestKey);

      operandVersion = "version-b";
      await act(async () => {await client.invalidateQueries({queryKey: ["models", "p", "other"]});});
      await waitFor(() => expect(result.current.scope.principalKey).not.toBe(deployedRevision));
      expect(result.current.contextKey).toBe(requestKey);
      expect(result.current.ready).toBe(true);
      expect(result.current.request).toEqual({model_personas: {other: "planner"}});
    } finally {
      vi.mocked(modelsApi.get).mockReset().mockResolvedValue({id: "m", deployed_version_id: "version-1"} as any);
    }
  });
});

describe("composite operand discovery and saved-library identity", () => {
  afterEach(() => {
    act(() => useBuilderStore.getState().reset());
    vi.mocked(fieldCompatibilityApi.surface).mockReset();
    vi.mocked(modelsApi.get).mockReset().mockImplementation(async (_p, id) =>
      ({ id, deployed_version_id: "version-1" } as any));
  });

  it("keeps joined operand data and wrappers while their inputs agree and refreshes them when one changes", async () => {
    useBuilderStore.getState().reset();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: React.ReactNode }) => React.createElement(QueryClientProvider, { client }, children);
    const operandVersions: Record<string, string> = { other: "version-1", third: "version-1" };
    vi.mocked(modelsApi.get).mockImplementation(async (_p, id) =>
      ({ id, deployed_version_id: operandVersions[id] ?? "version-1" } as any));
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, _m, scope) => ({
      model_id: "m", deployed_version_id: "version-1", persona_id: null, fact_group_id: scope.factGroupId ? "stale" : null,
      measures: ["sales"], composite_operand_models: { sales: ["m", "other"], margin: ["third"] },
    }) as any);
    const choose = (model: string, choice: { personaId?: string; factGroupId?: string }) =>
      act(() => useBuilderStore.getState().setWorkingSelection("p", model, choice));
    const { result, rerender } = renderHook(() => {
      const home = useBuilderWorkingScope("p", "m");
      return { discovery: useCompositeOperandDiscovery("p", "m", home), library: useSavedLibraryScope("p", "m", home) };
    }, { wrapper });
    await waitFor(() => expect(result.current.discovery.ready).toBe(true));
    choose("other", { personaId: "planner" });
    await waitFor(() => expect(result.current.discovery.catalogue.loading).toBe(false));
    const settled = result.current;
    expect(settled.discovery.foreignModelIds).toEqual(["other", "third"]);
    expect(settled.discovery.pickerModelIds).toEqual(["other", "third"]);
    expect(settled.library.modelPersonas).toEqual({ other: "planner" });

    rerender();
    act(() => useBuilderStore.getState().setWorkingSelection("another-project", "x", { personaId: "planner" }));
    expect(result.current.discovery).toBe(settled.discovery);
    expect(result.current.library).toBe(settled.library);

    choose("other", { personaId: "auditor" });
    expect(result.current.library.modelPersonas).toEqual({ other: "auditor" });
    expect(result.current.discovery.catalogueScope).not.toBe(settled.discovery.catalogueScope);
    expect(result.current.discovery.foreignModelIds).toBe(settled.discovery.foreignModelIds);

    choose("third", { factGroupId: "g-2" });
    expect(result.current.discovery.retainedModelIds).toEqual(["other", "third"]);
    expect(result.current.library.modelFactGroups).toEqual({ third: "g-2" });

    const beforeDeploy = result.current.discovery.catalogueScope.principalKey;
    operandVersions.other = "version-2";
    await act(async () => { await client.invalidateQueries({ queryKey: ["models", "p", "other"] }); });
    await waitFor(() => expect(result.current.discovery.catalogueScope.principalKey).not.toBe(beforeDeploy));

    // The surface no longer answers for the home choice: nothing stays available.
    choose("m", { factGroupId: "g-1" });
    await waitFor(() => expect(result.current.discovery.ready).toBe(false));
    expect(result.current.discovery.catalogueScope.principalKey).toBeNull();
    expect(result.current.discovery.foreignModelIds).toEqual([]);
  });
});

describe("Agent persisted persona authority over builder group choices", () => {
  it("uses persisted personas, never the builder persona, and keeps independent groups and failed metadata explicit", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(personasApi.list).mockResolvedValue([{id: "persona-1"}, {id: "agent-home"}, {id: "agent-foreign"}] as any);
    const {result, rerender} = renderHook((authority) => useBuilderWorkingScope("p", "m", ["other"], true, authority), {
      initialProps: {m: "agent-home", other: "agent-foreign"}, wrapper: createWrapper(),
    });
    await waitFor(() => expect(result.current.ready).toBe(true));
    act(() => {
      useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "persona-1", factGroupId: "g-1"});
      useBuilderStore.getState().setWorkingSelection("p", "other", {personaId: "persona-1", factGroupId: "g-2"});
    });
    expect(result.current.personaId).toBe("agent-home");
    expect(result.current.modelPersonas).toEqual({other: "agent-foreign"});
    expect(result.current.request).toEqual({fact_group_id: "g-1", model_personas: {other: "agent-foreign"}, model_fact_groups: {other: "g-2"}});
    const priorKey = result.current.contextKey;
    rerender({m: "deleted-agent-persona", other: "agent-foreign"});
    expect(result.current.ready).toBe(false);
    expect(result.current.personaId).toBe("deleted-agent-persona");
    expect(result.current.contextKey).not.toBe(priorKey);
    useBuilderStore.getState().reset();
    vi.mocked(personasApi.list).mockResolvedValue([{id: "persona-1", automatic_selection_allowed: true}] as any);
  });
});

describe("target verdict consumption", () => {
  afterEach(() => {
    act(() => useBuilderStore.getState().reset());
    vi.mocked(fieldCompatibilityApi.surface).mockReset();
    vi.mocked(modelsApi.get).mockReset().mockImplementation(async (_p, id) =>
      ({ id, deployed_version_id: "version-1" } as any));
  });

  const verdict = (group: string) => ({
    model_id: "m", deployed_version_id: "version-1", persona_id: "persona-1",
    fact_group_id: group, targets: [
      {kind: "table", id: "partial", status: "partial", reason: null},
      {kind: "column", id: "physical", table_id: "partial", status: "available", reason: null},
      {kind: "user_defined_attribute", id: "computed", table_id: "partial", status: "unavailable", reason: null},
      {kind: "table", id: "shared", status: "available", reason: null},
    ],
  });

  it("uses declared table/physical/UDA verdicts only and retains ordinary unscoped editing", async () => {
    useBuilderStore.getState().reset();
    const {result, rerender} = renderHook(() => useTargetAvailability("p", "m"), {wrapper: createWrapper()});
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    const settled = result.current;
    rerender();
    expect(result.current).toBe(settled);
    expect(result.current.allows("column", "unserved-draft")).toBe(true);
    expect(fieldCompatibilityApi.surface).not.toHaveBeenCalled();
    vi.mocked(fieldCompatibilityApi.surface).mockResolvedValue(verdict("g-1") as any);
    act(() => {
      result.current.working.setPersonaId("persona-1");
      result.current.working.setFactGroupId("g-1");
    });
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(result.current.status("table", "partial")).toBe("partial");
    expect(result.current.allows("table", "partial")).toBe(false);
    expect(result.current.allows("table", "partial", true)).toBe(true);
    expect(result.current.allows("column", "physical")).toBe(true);
    expect(result.current.allows("user_defined_attribute", "computed")).toBe(false);
    expect(result.current.allows("column", "computed")).toBe(false);
    expect(result.current.allows("column", "same-caption")).toBe(false);
    expect(result.current.allows("table", "shared")).toBe(true);
    expect(result.current.status("column", "unserved-draft")).toBe("unknown");
  });

  it("old callback references read the current group, not a previous answer or delayed fetch", async () => {
    useBuilderStore.getState().reset();
    let finishOld!: (value: any) => void;
    vi.mocked(fieldCompatibilityApi.surface)
      .mockImplementationOnce(() => new Promise((resolve) => {finishOld = resolve;}))
      .mockResolvedValueOnce({...verdict("g-2"), targets: [{kind: "column", id: "other", status: "available", reason: null}]} as any);
    const {result} = renderHook(() => useTargetAvailability("p", "m"), {wrapper: createWrapper()});
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    const guard = result.current.assertAvailable;
    const checkCurrent = result.current.assertCurrent;
    act(() => result.current.working.setFactGroupId("g-1"));
    await waitFor(() => expect(finishOld).toBeDefined());
    const oldKey = result.current.contextKey;
    expect(() => guard("column", "physical")).toThrow();
    act(() => result.current.working.setFactGroupId("g-2"));
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(() => guard("column", "other")).not.toThrow();
    expect(() => checkCurrent(oldKey)).toThrow();
    await act(async () => finishOld(verdict("g-1")));
    expect(result.current.allows("column", "physical")).toBe(false);
    expect(() => guard("column", "physical")).toThrow();
  });

  it("wrong-version or failed metadata cannot authorize a target", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(fieldCompatibilityApi.surface).mockResolvedValue({...verdict("g-1"), deployed_version_id: "old"} as any);
    const {result} = renderHook(() => useTargetAvailability("p", "m"), {wrapper: createWrapper()});
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    act(() => result.current.working.setFactGroupId("g-1"));
    await waitFor(() => expect(result.current.surface.data).toBeDefined());
    expect(result.current.ready).toBe(false);
    expect(() => result.current.assertAvailable("column", "physical")).toThrow();
    vi.mocked(fieldCompatibilityApi.surface).mockRejectedValue(new Error("Unavailable"));
    act(() => result.current.working.setFactGroupId("g-2"));
    await waitFor(() => expect(result.current.surface.isError).toBe(true));
    expect(result.current.ready).toBe(false);
    expect(result.current.allows("column", "physical")).toBe(false);
  });
});

describe("ordinary query target catalogue", () => {
  afterEach(() => {
    act(() => useBuilderStore.getState().reset());
    vi.mocked(fieldCompatibilityApi.surface).mockReset();
    vi.mocked(fieldCompatibilityApi.get).mockReset().mockResolvedValue({
      model_id: "m-1", version_id: "v-1", status: "compatible", measures: {}, multi_measure: null,
    } as any);
  });

  const catalogue = (group: string | null, ids = ["measure-a"]) => ({
    field_surface: {
      model_id: "m", deployed_version_id: "version-1", persona_id: "persona-1",
      fact_group_id: group, measures: ids, dimensions: ["dimension-a"],
      hierarchies: ["hierarchy-a"], columns: ["physical"], user_defined_attributes: ["computed"],
    },
  });

  it("uses the ordinary bound catalogue with full current context, never author-target inspection", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(fieldCompatibilityApi.get).mockResolvedValue(catalogue("g-1") as any);
    const {result} = renderHook(() => useTargetAvailability("p", "m", {query: true, foreignModelIds: ["other"]}),
      {wrapper: createWrapper()});
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    expect(result.current.allows("measure", "draft")).toBe(true);
    expect(fieldCompatibilityApi.get).not.toHaveBeenCalled();
    act(() => {
      result.current.working.setPersonaId("persona-1");
      result.current.working.setFactGroupId("g-1");
      result.current.working.setModelPersonas({other: "persona-1"});
      result.current.working.setModelFactGroups({other: "g-2"});
    });
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(fieldCompatibilityApi.get).toHaveBeenCalledWith("p", "m", expect.objectContaining({
      personaId: "persona-1", factGroupId: "g-1", deployedVersionId: "version-1",
      principalKey: expect.any(String), modelPersonas: {other: "persona-1"}, modelFactGroups: {other: "g-2"},
      // The field list alone: judging every pair takes many seconds on a large model.
      fieldSurfaceOnly: true,
    }));
    expect(fieldCompatibilityApi.surface).not.toHaveBeenCalled();
    expect(result.current.allows("measure", "measure-a")).toBe(true);
    expect(result.current.allows("dimension", "dimension-a")).toBe(true);
    expect(result.current.allows("hierarchy", "hierarchy-a")).toBe(true);
    expect(result.current.allows("column", "physical")).toBe(true);
    expect(result.current.allows("user_defined_attribute", "computed")).toBe(true);
    expect(result.current.allows("column", "computed")).toBe(false);
    expect(result.current.allows("measure", "same-caption")).toBe(false);
    expect(result.current.allows("table", "unrepresented")).toBe(false);
  });

  it("keeps explicit hidden WHERE verdicts separate from discovery and reads current filter context", async () => {
    useBuilderStore.getState().reset();
    let finishOld!: (value: any) => void;
    const filtered = (group: string, ids: string[]) => ({
      field_surface: {...catalogue(group).field_surface, filter_dimensions: ids,
        grouping: {conformed_dimensions: group === "g-1" ? [{id: "shared", name: "shared"}] : []}},
    });
    vi.mocked(fieldCompatibilityApi.get)
      .mockResolvedValueOnce(filtered("g-1", ["dimension-a", "saved-hidden"]) as any)
      .mockImplementationOnce(() => new Promise(resolve => {finishOld = resolve;}))
      .mockResolvedValueOnce(filtered("g-1", []) as any);
    const {result} = renderHook(() => useTargetAvailability("p", "m", {query: true}),
      {wrapper: createWrapper()});
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    act(() => result.current.working.setFactGroupId("g-1"));
    await waitFor(() => expect(result.current.ready).toBe(true));
    const allowsFilter = result.current.allowsFilter;
    expect(result.current.allows("dimension", "saved-hidden")).toBe(false);
    expect(allowsFilter("saved-hidden")).toBe(true);
    expect(allowsFilter("same-caption-draft")).toBe(false);
    // Bug-19486: a field shared by fact groups is offered on the axes and as a filter.
    expect(result.current.allows("dimension", "shared")).toBe(true);
    expect(allowsFilter("shared")).toBe(true);
    act(() => result.current.working.setFactGroupId("g-2"));
    await waitFor(() => expect(finishOld).toBeDefined());
    expect(allowsFilter("saved-hidden")).toBe(false);
    act(() => result.current.working.setFactGroupId("g-1"));
    await waitFor(() => expect(allowsFilter("saved-hidden")).toBe(false));
    expect(result.current.ready).toBe(true);
    await act(async () => finishOld(filtered("g-2", ["saved-hidden"])));
    expect(allowsFilter("saved-hidden")).toBe(false);
    expect(fieldCompatibilityApi.surface).not.toHaveBeenCalled();
  });

  it("withholds stale, wrong-version and failed catalogue answers without an unrestricted fallback", async () => {
    useBuilderStore.getState().reset();
    let finishOld!: (value: any) => void;
    vi.mocked(fieldCompatibilityApi.get)
      .mockImplementationOnce(() => new Promise((resolve) => {finishOld = resolve;}))
      .mockResolvedValueOnce(catalogue("g-2", ["measure-b"]) as any);
    const {result} = renderHook(() => useTargetAvailability("p", "m", {query: true}), {wrapper: createWrapper()});
    await waitFor(() => expect(result.current.working.ready).toBe(true));
    const guard = result.current.assertAvailable;
    act(() => result.current.working.setFactGroupId("g-1"));
    await waitFor(() => expect(finishOld).toBeDefined());
    expect(() => guard("measure", "measure-a")).toThrow();
    act(() => result.current.working.setFactGroupId("g-2"));
    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(() => guard("measure", "measure-b")).not.toThrow();
    await act(async () => finishOld(catalogue("g-1")));
    expect(() => guard("measure", "measure-a")).toThrow();
    vi.mocked(fieldCompatibilityApi.get).mockResolvedValue({
      field_surface: {...catalogue("g-1").field_surface, deployed_version_id: "old"},
    } as any);
    act(() => result.current.working.setPersonaId("persona-1"));
    await waitFor(() => expect(result.current.surface.data).toBeDefined());
    expect(result.current.ready).toBe(false);
    vi.mocked(fieldCompatibilityApi.get).mockRejectedValue(new Error("Catalogue unavailable"));
    act(() => result.current.working.setFactGroupId("g-1"));
    await waitFor(() => expect(result.current.surface.isError).toBe(true));
    expect(() => guard("measure", "measure-a")).toThrow();
    expect(fieldCompatibilityApi.surface).not.toHaveBeenCalled();
  });
});

// Bug-8113 / Bug-11204 / Bug-11206: the pocket settling poll.
describe("pocketIsSettling / pocketsSettlingPollMs", () => {
  const base = {
    status: "stale",
    last_refresh_at: "2026-07-01T00:00:00Z",
    created_at: "2026-07-01T00:00:00Z",
    retired_at: null,
  };
  const NOW = Date.parse("2026-10-12T00:00:00Z");

  it("a retired pocket never settles", async () => {
    const { pocketIsSettling } = await import("./hooks");
    expect(pocketIsSettling({ ...base, status: "invalidating", retired_at: "2026-10-01T00:00:00Z" }, NOW)).toBe(false);
  });

  it("an invalidating pocket settles regardless of age", async () => {
    const { pocketIsSettling } = await import("./hooks");
    expect(pocketIsSettling({ ...base, status: "invalidating" }, NOW)).toBe(true);
  });

  it("a failed pocket without a refresh does not settle", async () => {
    const { pocketIsSettling } = await import("./hooks");
    expect(pocketIsSettling({ ...base, status: "failed", last_refresh_at: null, created_at: "2026-10-11T23:00:00Z" }, NOW)).toBe(false);
  });

  it("a fresh pocket that was refreshed does not settle", async () => {
    const { pocketIsSettling } = await import("./hooks");
    expect(pocketIsSettling({ ...base, status: "fresh" }, NOW)).toBe(false);
  });

  it("a never-refreshed pocket settles inside the window, not after it", async () => {
    const { pocketIsSettling } = await import("./hooks");
    const created = { ...base, last_refresh_at: null };
    expect(pocketIsSettling({ ...created, created_at: "2026-10-11T23:30:00Z" }, NOW)).toBe(true);
    expect(pocketIsSettling({ ...created, created_at: "2026-07-01T00:00:00Z" }, NOW)).toBe(false);
  });

  it("polls fast while settling, backs off after the window, stops when settled", async () => {
    const { pocketsSettlingPollMs } = await import("./hooks");
    const key = ["pockets", "p-1", "m-1"];
    const settling = [{ ...base, status: "invalidating" }];
    expect(pocketsSettlingPollMs(key, settling, NOW)).toBe(5000);
    // Still fast just inside the window of continuous observation.
    expect(pocketsSettlingPollMs(key, settling, NOW + 59 * 60 * 1000)).toBe(5000);
    // Backs off after an hour of continuous settling (stuck invalidating).
    expect(pocketsSettlingPollMs(key, settling, NOW + 61 * 60 * 1000)).toBe(60_000);
    // Settled list: no poll, and the observation resets for the next create.
    expect(pocketsSettlingPollMs(key, [{ ...base, status: "fresh" }], NOW)).toBe(false);
    expect(pocketsSettlingPollMs(key, settling, NOW + 62 * 60 * 1000)).toBe(5000);
  });
});


describe("model statistics access", () => {
  it("removes cached statistics when authoring access is withdrawn", async () => {
    useBuilderStore.getState().setReadOnly(false);
    vi.mocked(optimizerApiClient.getSourceStatistics).mockResolvedValue({
      source_id: "s-1", tables: [{ columns: [{ model_column_id: "c-1", distinct_count: 8 }] }], joins: [],
    } as never);
    const { result, unmount, rerender } = renderHook(() => useModelSourceStatistics("p-1", "m-1"), { wrapper: createWrapper() });
    await waitFor(() => expect(result.current.columnStatsMap["c-1"].distinct_count).toBe(8));
    const settled = result.current;
    rerender();
    expect(result.current).toBe(settled);
    const calls = vi.mocked(optimizerApiClient.getSourceStatistics).mock.calls.length;
    act(() => useBuilderStore.getState().setReadOnly(true));
    expect(result.current.columnStatsMap).toEqual({});
    expect(optimizerApiClient.getSourceStatistics).toHaveBeenCalledTimes(calls);
    unmount();
    useBuilderStore.getState().setReadOnly(false);
  });
});
