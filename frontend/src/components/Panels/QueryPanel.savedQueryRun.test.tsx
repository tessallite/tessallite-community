import { beforeEach, describe, expect, it, vi } from "vitest";
import { StrictMode } from "react";
import { act, fireEvent, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { I18nContext, getMessages } from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";

const executeMock = vi.fn();

vi.mock("../../api/client", () => ({
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {get: vi.fn().mockResolvedValue({slug: "model-1", deployed_version_id: "v1"})},
  factGroupsApi: {list: vi.fn().mockResolvedValue([])},
  personasApi: {list: vi.fn().mockResolvedValue([])},
  fieldCompatibilityApi: {
    surface: vi.fn().mockResolvedValue({
      model_id: "model-1", deployed_version_id: "v1", persona_id: null, fact_group_id: null,
      measures: [], composite_operand_models: {},
    }),
  },
  queryRouterApiClient: {
    namedObjects: vi.fn().mockResolvedValue({
      parameters: [],
      named_sets: [],
      named_queries: [],
    }),
    validate: vi.fn(),
    explain: vi.fn(),
    execute: (...args: unknown[]) => executeMock(...args),
  },
  savedQueriesApi: { create: vi.fn() },
}));

vi.mock("../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../api/hooks")>()),
  useModel: () => ({ data: { slug: "model-1" } }),
  useMeasures: () => ({ data: [] }),
}));

vi.mock("../Persona/PersonaPicker", () => ({ default: () => null }));
vi.mock("../Builder/PipelineDiagram", () => ({ default: () => null }));
vi.mock("../Builder/UnsavedDeployWarning", () => ({ default: () => null }));
vi.mock("../Sql/SqlQueryEditor", () => ({
  default: ({ value, onDialectChange }: { value: string; onDialectChange: (value: string) => void }) => (
    <div data-testid="sql-editor">{value}<button onClick={() => onDialectChange("bigquery")}>Use BigQuery</button></div>
  ),
  formatSql: (sql: string) => sql,
}));

import QueryPanel from "./QueryPanel";

const en = getMessages("en");

describe("Bug-9396 saved-query Play", () => {
  beforeEach(() => {
    executeMock.mockReset();
    executeMock.mockResolvedValue({
      columns: [],
      rows: [],
      row_count: 0,
      route: "source",
      execution_time_ms: 1,
    });
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setPendingSql(null);
  });

  it("executes the saved SQL when Query Panel consumes the Play request", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    const { findByText } = render(
      <StrictMode>
        <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
          <QueryClientProvider client={client}>
            <I18nContext.Provider value={en}>
              <Routes>
                <Route
                  path="/projects/:projectId/models/:modelId"
                  element={<QueryPanel />}
                />
              </Routes>
            </I18nContext.Provider>
          </QueryClientProvider>
        </MemoryRouter>
      </StrictMode>,
    );

    fireEvent.click(await findByText("Use BigQuery"));
    act(() => useBuilderStore.getState().setPendingSql("SELECT 42"));
    await waitFor(() => {
      expect(executeMock).toHaveBeenCalledWith(
        expect.objectContaining({
          model_id: "model-1",
          raw_query: "SELECT 42",
          dialect: "postgresql",
        }),
        null,
      );
      expect(executeMock).toHaveBeenCalledTimes(1);
    });
  });
});

describe("result freshness after a run", () => {
  function renderPanel() {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
        <QueryClientProvider client={client}>
          <I18nContext.Provider value={en}>
            <Routes>
              <Route path="/projects/:projectId/models/:modelId" element={<QueryPanel />} />
            </Routes>
          </I18nContext.Provider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
  }

  function result(route_type: string, freshness: unknown) {
    return {
      columns: ["n"], rows: [{ n: 1 }], rows_returned: 1, route_type,
      execution_ms: 1, bytes_processed: 0, freshness,
    };
  }

  beforeEach(() => {
    executeMock.mockReset();
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setPendingSql("SELECT 1");
  });

  it("states that a live source result is current", async () => {
    executeMock.mockResolvedValue({
      ...result("source", { is_live: true, last_refreshed_at: null, is_stale: false }),
      bytes_processed: 1,
    });
    const { findByTestId, findByText } = renderPanel();
    expect(await findByText("1 byte processed")).toBeVisible();
    expect((await findByTestId("result-freshness")).textContent).toBe(
      "This result was read live from the source, so it is current as of now.",
    );
  });

  it("shows the previous refresh time while an invalidated result reads live", async () => {
    const lastRefresh = "2026-10-01T08:00:00Z";
    executeMock.mockResolvedValue(result("source", {
      is_live: true, is_stale: false, last_refreshed_at: lastRefresh,
      source_invalidated_at: "2026-10-01T09:00:00Z",
    }));
    const { findByTestId } = renderPanel();
    const text = (await findByTestId("result-freshness")).textContent;
    expect(text).toContain("Live after source update");
    expect(text).toContain(new Date("2026-10-01T09:00:00Z").toLocaleString());
    expect(text).toContain(new Date(lastRefresh).toLocaleString());
  });

  it("describes mixed freshness and keeps each invalidation with its own refresh", async () => {
    const first = { invalidated_at: "2026-10-01T09:00:00Z", last_refreshed_at: "2026-10-01T08:00:00Z" };
    const second = { invalidated_at: "2026-10-02T09:00:00Z", last_refreshed_at: "2026-10-02T08:00:00Z" };
    executeMock.mockResolvedValue(result("composite", {
      is_live: false, is_stale: false, source_invalidated_at: second.invalidated_at,
      last_refreshed_at: second.last_refreshed_at, source_invalidations: [second, first],
    }));
    const { findByTestId } = renderPanel();
    const text = (await findByTestId("result-freshness")).textContent;
    expect(text).toContain("Part of this answer was read live");
    for (const pair of [first, second]) {
      expect(text).toContain(
        `Stored result invalidated at ${new Date(pair.invalidated_at).toLocaleString()}. Last successful refresh: ${new Date(pair.last_refreshed_at).toLocaleString()}.`,
      );
    }
  });

  it("F4 / Bug-12379: identifies cached source results without claiming a live read", async () => {
    executeMock.mockResolvedValue({ ...result("source", { is_live: true }), cache_status: "cache_hit" });
    const { findByTestId, findByText } = renderPanel();
    expect(await findByText(/Result cache \(original route: Source\)/)).toBeTruthy();
    expect((await findByTestId("result-freshness")).textContent).toBe(
      "This result was served from the result cache. The source was not read again for this request.",
    );
  });

  it.each(["hit", "partial", "miss"])("F5: displays a composite %s outcome", async (acceleration) => {
    executeMock.mockResolvedValue({ ...result("composite", null), acceleration });
    const { findByText } = renderPanel();
    expect(await findByText(en[`diagnostics.${acceleration}Label`])).toBeTruthy();
  });

  it("states the as-of time of an accelerated result and flags a stale one", async () => {
    executeMock.mockResolvedValue(
      result("aggregate", { is_live: false, last_refreshed_at: "2026-10-01T08:00:00Z", is_stale: true }),
    );
    const { findByTestId } = renderPanel();
    const text = (await findByTestId("result-freshness")).textContent ?? "";
    expect(text).toContain("(may be behind)");
    expect(text).toContain(new Date("2026-10-01T08:00:00Z").toLocaleString());
  });

  it("keeps the materialization time and stale warning on cached accelerated results", async () => {
    executeMock.mockResolvedValue({ ...result("aggregate", {
      is_live: false, last_refreshed_at: "2026-10-01T08:00:00Z", is_stale: true,
    }), cache_status: "cache_hit" });
    const { findByTestId } = renderPanel();
    const text = (await findByTestId("result-freshness")).textContent ?? "";
    expect(text).toContain("served from the result cache");
    expect(text).toContain("(may be behind)");
    expect(text).toContain(new Date("2026-10-01T08:00:00Z").toLocaleString());
  });

  it("shows the last successful refresh alongside a failed refresh attempt", async () => {
    const refreshedAt = "2026-10-01T08:00:00Z";
    executeMock.mockResolvedValue(result("aggregate", {
      is_live: false, is_stale: false, last_refreshed_at: refreshedAt, latest_refresh_failed: true,
    }));
    const { findByTestId } = renderPanel();
    const text = (await findByTestId("result-freshness")).textContent ?? "";
    expect(text).toContain(new Date(refreshedAt).toLocaleString());
    expect(text).toContain("The latest refresh attempt failed.");
  });

  it("shows both timestamps and the refresh warning for a reused combined answer", async () => {
    const refreshedAt = "2026-10-01T08:00:00Z";
    const publishedAt = "2026-10-01T10:00:00Z";
    executeMock.mockResolvedValue(result("composite", {
      is_live: false, is_stale: false, last_refreshed_at: refreshedAt,
      latest_refresh_failed: true, oldest_working_table_published_at: publishedAt,
    }));
    const { findByTestId } = renderPanel();
    const text = (await findByTestId("result-freshness")).textContent ?? "";
    expect(text).toContain(`As of ${new Date(refreshedAt).toLocaleString()}`);
    expect(text).toContain("The latest refresh attempt failed.");
    expect(text).toContain(`Oldest working table published ${new Date(publishedAt).toLocaleString()}.`);
  });

  it("claims nothing for an accelerated result with no known age", async () => {
    executeMock.mockResolvedValue(result("aggregate", null));
    const { findByText, queryByTestId } = renderPanel();
    await findByText("1");
    expect(queryByTestId("result-freshness")).toBeNull();
  });
});
