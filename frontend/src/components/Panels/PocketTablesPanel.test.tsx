import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, waitFor, act, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";
import { pocketsApi } from "../../api/client";
import { restoreModelDraft } from "../Builder/modelCacheInvalidation";
import PocketTablesPanel from "./PocketTablesPanel";

// Bug-6999: DELETE pocket is require_role("admin") on the backend
// (api/pockets.py), while create/edit are require_role("modeler"). The panel
// must gate the Delete button on admin and surface a delete failure.

const POCKET = {
  id: "pocket-1",
  model_id: "model-1",
  target_id: "target-1",
  physical_table_name: "pkt_orders_slice",
  target_schema: null,
  defining_sql: "SELECT 1",
  query_fingerprint: "fp",
  predicate_set_hash: "ph",
  row_count: 10,
  storage_bytes: 1000,
  refresh_policy: "manual",
  refresh_cron: null,
  incremental_column: null,
  incremental_lookback_hours: null,
  ttl_days: 14,
  status: "fresh",
  failure_reason: null,
  last_refresh_at: null,
  last_access_at: null,
  last_match_at: null,
  hit_count: 3,
  time_saved_ms_total: 0,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-01T00:00:00Z",
  retired_at: null,
  predicates: [],
};

const listPocketsMock = vi.fn().mockResolvedValue([POCKET]);
vi.mock("../../api/hooks", async () => {
 const { useQuery } = await vi.importActual<typeof import("@tanstack/react-query")>("@tanstack/react-query");
 return {
  usePockets: (projectId: string, modelId: string) => useQuery({ queryKey: ["pockets", projectId, modelId], queryFn: () => listPocketsMock() }),
  // Bug-9023 OlderThanModelDataChip reads the model; no refresh date yet.
  useModel: () => ({ data: undefined }),
  useTargets: () => ({ data: [{ id: "target-1", display_name: "Orders" }] }),
  useFactGroups: () => ({ data: [], isLoading: false, isError: false }),
 };
});

const deleteMock = vi.fn();
const getMetricsMock = vi.fn().mockResolvedValue({ total_pockets: 0, top_pockets: [] });
const pocketViolationSummaryMock = vi.fn().mockResolvedValue({});
vi.mock("../../api/client", () => ({
  pocketsApi: {
    delete: (...args: unknown[]) => deleteMock(...args),
    refresh: vi.fn(),
    getMetrics: (...args: unknown[]) => getMetricsMock(...args),
    getPolicy: vi.fn().mockResolvedValue(null),
    listRuns: vi.fn().mockResolvedValue([]),
  },
  dataQualityApi: {
    pocketViolationSummary: (...args: unknown[]) => pocketViolationSummaryMock(...args),
  },
}));

vi.mock("../Confirm", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

vi.mock("./PocketSuggestionsPanel", () => ({ default: () => null }));

function setRole(role: string) {
  localStorage.setItem("user_role", role);
}

function renderPanel() {
  useBuilderStore.getState().reset();
  useBuilderStore.getState().setReadOnly(false);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <Routes>
            <Route
              path="/projects/:projectId/models/:modelId"
              element={<PocketTablesPanel />}
            />
          </Routes>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { ...view, qc };
}

beforeEach(() => {
  listPocketsMock.mockReset().mockResolvedValue([POCKET]);
  pocketViolationSummaryMock.mockReset().mockResolvedValue({});
});

describe("PocketTablesPanel delete gating (Bug-6999)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setReadOnly(false);
    deleteMock.mockResolvedValue(undefined);
  });

  it("hides the Delete button for a modeler (backend requires admin)", async () => {
    setRole("modeler");
    renderPanel();
    expect(await screen.findByText("Ready")).toBeVisible();
    // Edit is visible for a modeler; Delete must not be.
    await screen.findByRole("button", { name: /edit/i });
    expect(
      screen.queryByRole("button", { name: /delete/i }),
    ).not.toBeInTheDocument();
  });

  it("shows the Delete button for a tenant admin", async () => {
    setRole("tenant_admin");
    listPocketsMock.mockResolvedValue([{ ...POCKET, status: "waiting_for_data" }]);
    renderPanel();
    expect(await screen.findByText("Waiting for data")).toBeVisible();
    expect(
      await screen.findByRole("button", { name: /delete/i }),
    ).toBeInTheDocument();
  });

  it("shows the escape character alongside the stored LIKE pattern", async () => {
    listPocketsMock.mockResolvedValueOnce([{
      ...POCKET,
      predicates: [{
        id: "region-pattern",
        column_name: "region",
        operator: "like",
        value_json: { pattern: "West!_%", like_escape: "!" },
      }],
    }]);
    renderPanel();
    expect((await screen.findByText("West!_%")).parentElement).toHaveTextContent(/West!_% ESCAPE "!"/);
  });

  it("updates the list and open editor after a target move, restore and rebuild", async () => {
    listPocketsMock.mockResolvedValueOnce([{
      ...POCKET,
      status: "stale",
      invalidation_reason: "The target moved to another dataset.",
    }]);
    const { qc } = renderPanel();
    expect(await screen.findByText("Rebuild required: The target moved to another dataset."))
      .toBeInTheDocument();

    await userEvent.click(await screen.findByRole("button", { name: /edit/i }));
    const reason = "Model definition changed; pocket rebuild required.";
    await act(async () => {
      await restoreModelDraft(qc, "project-1", "model-1", async () => {
        listPocketsMock.mockResolvedValueOnce([{
          ...POCKET, status: "stale", invalidation_reason: reason, failure_reason: "Storage unavailable",
        }]);
      });
    });
    const notice = `Rebuild required: ${reason}`;
    await waitFor(() => expect(screen.getAllByText(notice)).toHaveLength(2));
    expect(screen.getByText("Previous failure: Storage unavailable")).toBeInTheDocument();
    expect(screen.queryByText(/Validation failed:/)).not.toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveAttribute("readonly");

    await act(() => qc.invalidateQueries({ queryKey: ["pockets"] }));
    await waitFor(() => expect(screen.queryAllByText(notice)).toHaveLength(0));
  });

  it("surfaces an error when delete fails instead of failing silently", async () => {
    setRole("tenant_admin");
    deleteMock.mockRejectedValue({
      response: { data: { detail: "pocket in use" } },
    });
    renderPanel();
    const del = await screen.findByRole("button", { name: /delete/i });
    await userEvent.click(del);
    await waitFor(() =>
      expect(screen.getByText(/could not delete pocket table/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/pocket in use/i)).toBeInTheDocument();
  });

  // Bug-8391: NOT_RLS_SAFE must resolve through the en catalogue, never the
  // raw humanized token "Not rls safe".
  it("shows unknown physical storage without a zero-byte total (Bug-11312)", async () => {
    getMetricsMock.mockResolvedValue({
      total_pockets: 1, top_pockets: [], pocket_hit_rate: 0,
      pocket_time_savings: { accelerated_runs: 0, measured: null, estimated: null },
      pocket_storage_bytes: null, pocket_evictions_24h: 0,
    });
    renderPanel();
    const storageLabel = await screen.findByText("Storage");
    expect(within(storageLabel.parentElement!).getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("0 B")).toBeNull();
  });

  it("labels the NOT_RLS_SAFE skip reason through i18n (Bug-8391)", async () => {
    setRole("tenant_admin");
    getMetricsMock.mockResolvedValue({
      total_pockets: 1,
      top_pockets: [],
      pocket_hit_rate: 0,
      pocket_time_saved_ms: 0,
      pocket_storage_bytes: 0,
      pocket_evictions_24h: 0,
      zero_match_fresh_pockets: 1,
      top_skip_reason: "not_rls_safe",
      top_skip_count: 3,
    });
    renderPanel();
    expect(
      await screen.findByText(/Pocket cannot be filtered by the active row-security rules/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Not rls safe/i)).toBeNull();
  });
});


describe("Pocket status chips (Bug-10581)", () => {
  it.each([
    ["pending", "MuiChip-colorWarning"],
    ["invalid", "MuiChip-colorError"],
    ["disabled", "MuiChip-colorDefault"],
    ["retired", "MuiChip-colorDefault"],
  ])("colours a %s pocket like the aggregate card", async (status, colourClass) => {
    listPocketsMock.mockResolvedValueOnce([{ ...POCKET, status }]);
    setRole("tenant_admin");
    const { container } = renderPanel();
    await screen.findByRole("button", { name: /edit/i });
    const chips = Array.from(container.querySelectorAll(".MuiChip-root"));
    expect(chips.some((chip) => chip.classList.contains(colourClass))).toBe(true);
    expect(chips.some((chip) => chip.className.includes("MuiChip-colorSuccess"))).toBe(false);
  });
});

describe("Pocket list loading", () => {
  it("distinguishes initial failure from empty and retries", async () => {
    listPocketsMock.mockRejectedValueOnce(new Error("list unavailable")).mockResolvedValue([]);
    renderPanel();
    expect(await screen.findByText("list unavailable")).toBeInTheDocument();
    expect(screen.queryByText(/No pocket tables defined/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/No pocket tables defined/)).toBeInTheDocument();
    expect(listPocketsMock).toHaveBeenCalledTimes(2);
  });
  it("retains pockets after a failed refresh", async () => {
    listPocketsMock.mockResolvedValueOnce([POCKET]).mockRejectedValue(new Error("refresh unavailable"));
    const { qc } = renderPanel();
    await screen.findByText(POCKET.physical_table_name);
    await act(() => qc.invalidateQueries({ queryKey: ["pockets"] }));
    expect(await screen.findByText("refresh unavailable")).toBeInTheDocument();
    expect(screen.getByText(POCKET.physical_table_name)).toBeInTheDocument();
    expect(screen.queryByText(/No pocket tables defined/)).not.toBeInTheDocument();
  });
});


it("shows a refresh refusal on the pocket list", async () => {
  setRole("modeler");
  vi.mocked(pocketsApi.refresh).mockRejectedValueOnce({
    response: { data: { detail: "The pocket cannot be refreshed" } },
  });
  renderPanel();
  await userEvent.setup().click(await screen.findByRole("button", { name: en["pocketTables.rebuildButton"] }));
  expect(await screen.findByText("The pocket cannot be refreshed")).toBeInTheDocument();
});

it("uses singular and plural data quality violation tooltips on pocket cards", async () => {
  const user = userEvent.setup();
  pocketViolationSummaryMock.mockResolvedValue({ [POCKET.id]: 1 });
  const first = renderPanel();
  const singleChip = await screen.findByText("1");
  await user.hover(singleChip);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("1 data quality violation");
  expect(screen.getByRole("tooltip")).not.toHaveTextContent("1 data quality violations");
  await user.unhover(singleChip);
  first.unmount();

  pocketViolationSummaryMock.mockResolvedValue({ [POCKET.id]: 2 });
  renderPanel();
  const multiChip = await screen.findByText("2");
  await user.hover(multiChip);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("2 data quality violations");
});
