import en, { I18nContext, loadLocale } from "../../i18n";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";

const useDownstreamAssetsMock = vi.fn();
const useDownstreamAssetSummaryMock = vi.fn();
const useGatewayQueryReferencesMock = vi.fn();
const useColumnUsageMock = vi.fn();
const createMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const scanMock = vi.fn();
const isTenantAdminMock = vi.fn();

vi.mock("../../auth/currentUser", () => ({ isTenantAdmin: () => isTenantAdminMock() }));

vi.mock("../../api/hooks", () => ({
  useModelPolicyAccess: () => true,
  useDownstreamAssets: (...args: unknown[]) => useDownstreamAssetsMock(...args),
  useDownstreamAssetSummary: (...args: unknown[]) =>
    useDownstreamAssetSummaryMock(...args),
  useGatewayQueryReferences: (...args: unknown[]) =>
    useGatewayQueryReferencesMock(...args),
  useColumnUsage: (...args: unknown[]) => useColumnUsageMock(...args),
}));

vi.mock("../../api/client", () => ({
  downstreamAssetsApi: {
    create: (...args: unknown[]) => createMock(...args),
    update: (...args: unknown[]) => updateMock(...args),
    delete: (...args: unknown[]) => deleteMock(...args),
  },
  impactScanApi: {
    scan: (...args: unknown[]) => scanMock(...args),
  },
}));

import ImpactPanel from "./ImpactPanel";

function renderPanel(messages = en) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
            <Routes>
              <Route path="/p/:projectId/m/:modelId" element={<ImpactPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("ImpactPanel", () => {
  beforeEach(() => {
    isTenantAdminMock.mockReturnValue(true);
    useDownstreamAssetsMock.mockReset();
    useDownstreamAssetSummaryMock.mockReset();
    useGatewayQueryReferencesMock.mockReset();
    useColumnUsageMock.mockReset();
    useColumnUsageMock.mockReturnValue({
      data: {
        model_id: "model-1",
        total_queries_parsed: 0,
        total_queries_skipped: 0,
        logs_available: 0,
        truncated: false,
        columns: [],
      },
      isLoading: false,
      isError: false,
    });
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    scanMock.mockReset();
  });

  it("renders heading", () => {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel();
    expect(screen.getByText("Usage & Downstream Assets")).toBeTruthy();
  });

  it("shows empty state when no assets", () => {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel();
    expect(
      screen.getByText(/No downstream assets tagged yet/),
    ).toBeTruthy();
  });

  it("links web assets and lets a modeller rename a legacy asset without sending its URL", async () => {
    const asset = {
      id: "a1",
      model_id: "m1",
      asset_type: "dashboard",
      asset_name: "Sales Dashboard",
      asset_url: "https://example.invalid/sales",
      owner: "alice",
      notes: null,
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
      column_ids: [],
    };
    useDownstreamAssetsMock.mockReturnValue({
      data: [
        asset,
        { ...asset, id: "a2", asset_name: "Legacy Report", asset_url: "mailto:reports@example.invalid", owner: "bob" },
      ],
      isLoading: false,
    });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 2, by_type: { dashboard: 2 } },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel();
    expect(screen.getByRole("link", { name: "Sales Dashboard" })).toHaveAttribute("href", asset.asset_url);
    expect(screen.getByText("Legacy Report")).toBeVisible();
    expect(screen.queryByRole("link", { name: "Legacy Report" })).toBeNull();
    expect(screen.getByText("alice")).toBeTruthy();

    const user = userEvent.setup();
    const legacyRow = screen.getByRole("row", { name: /Legacy Report/ });
    await user.click(within(legacyRow).getByRole("button", { name: "Edit" }));
    const dialog = screen.getByRole("dialog");
    const name = within(dialog).getByRole("textbox", { name: "Name" });
    await user.clear(name);
    await user.type(name, "Renamed Legacy Report");
    await user.click(within(dialog).getByRole("button", { name: "Update" }));

    expect(updateMock).toHaveBeenCalledWith("proj-1", "model-1", "a2", expect.objectContaining({
      asset_name: "Renamed Legacy Report",
      asset_url: null,
    }));
  });

  it.each([
    ["en", 1, { ml_job: 1 }, "1 downstream asset depends on this model (1 ML job)."],
    ["en", 3, { dashboard: 1, ml_job: 2 }, "3 downstream assets depend on this model (1 dashboard, 2 ML jobs)."],
    ["fr", 1, { ml_job: 1 }, "1 actif en aval dépend de ce modèle (1 tâche ML)."],
    ["fr", 3, { dashboard: 1, ml_job: 2 }, "3 actifs en aval dépendent de ce modèle (1 tableau de bord, 2 tâches ML)."],
    ["fr", 1, {}, "1 actif en aval dépend de ce modèle."],
    ["fr", 3, {}, "3 actifs en aval dépendent de ce modèle."],
  ] as const)("shows readable asset types and the count summary in %s for %i assets", async (locale, total, byType, summary) => {
    useDownstreamAssetsMock.mockReturnValue({
      data: [{ id: "job-1", asset_type: "ml_job", asset_name: "Forecast", column_ids: [] }],
      isLoading: false,
    });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total, by_type: byType },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel(await loadLocale(locale));
    expect(screen.getByText(summary)).toBeVisible();
    expect(within(screen.getByRole("row", { name: /Forecast/ })).getByText(locale === "fr" ? "Tâche de ML" : "ML Job")).toBeVisible();
  });

  it("opens add asset dialog", async () => {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Add Asset"));
    await waitFor(() => {
      expect(screen.getByText("Add Downstream Asset")).toBeTruthy();
    });
  });

  // Bug-8937/R2-B01: createMut/updateMut had no onError at all, so a failed
  // save closed the dialog silently with no error surfaced to the user.
  it("shows the server's structured error when creating an asset fails", async () => {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });
    createMock.mockRejectedValue({
      response: { data: { detail: { message: "asset_name already exists" } } },
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Add Asset"));
    await waitFor(() => {
      expect(screen.getByText("Add Downstream Asset")).toBeTruthy();
    });
    const dialog = screen.getByRole("dialog");
    await user.type(within(dialog).getByRole("textbox", { name: "Name" }), "Executive Dashboard");
    await user.click(within(dialog).getByText("Create"));

    expect(await screen.findByText("asset_name already exists")).toBeTruthy();
    // The dialog must stay open on failure — a silent close on error was
    // exactly the defect (the mutation had no onError to prevent it).
    expect(screen.getByText("Add Downstream Asset")).toBeTruthy();
  });

  // R3 (round-3 external review): updateMut shares the exact same onError
  // wiring as createMut, but no test exercised the edit/update path at all
  // (success or failure) — updateMock was not even mocked in this file. This
  // is the direct behavior test for the update side of Bug-8937's fix.
  it("shows the server's structured error when updating an asset fails", async () => {
    useDownstreamAssetsMock.mockReturnValue({
      data: [
        {
          id: "a1",
          model_id: "m1",
          asset_type: "dashboard",
          asset_name: "Sales Dashboard",
          asset_url: null,
          owner: "alice",
          notes: null,
          created_at: "2026-01-01",
          updated_at: "2026-01-01",
          column_ids: [],
        },
      ],
      isLoading: false,
    });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 1, by_type: { dashboard: 1 } },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });
    updateMock.mockRejectedValue({
      response: { data: { detail: { message: "asset_name already exists" } } },
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Edit" }));
    await waitFor(() => {
      expect(screen.getByText("Edit Asset")).toBeTruthy();
    });
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByText("Update"));

    expect(await screen.findByText("asset_name already exists")).toBeTruthy();
    // The dialog must stay open on failure, exactly like the create path.
    expect(screen.getByText("Edit Asset")).toBeTruthy();
    expect(updateMock).toHaveBeenCalledWith("proj-1", "model-1", "a1", expect.any(Object));
  });

  // Bug-9576 (R3-04, round-2 recheck): deleteMut had no onError — a failed
  // delete removed nothing but gave the user no indication anything went
  // wrong.
  it("shows the server's error when deleting an asset fails", async () => {
    useDownstreamAssetsMock.mockReturnValue({
      data: [
        {
          id: "a1",
          model_id: "m1",
          asset_type: "dashboard",
          asset_name: "Sales Dashboard",
          asset_url: null,
          owner: "alice",
          notes: null,
          created_at: "2026-01-01",
          updated_at: "2026-01-01",
          column_ids: [],
        },
      ],
      isLoading: false,
    });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 1, by_type: { dashboard: 1 } },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });
    deleteMock.mockRejectedValue({
      response: { data: { detail: { message: "asset is referenced elsewhere" } } },
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.click(await screen.findByRole("button", { name: /delete/i }));

    expect(await screen.findByText("asset is referenced elsewhere")).toBeTruthy();
    // The asset must still be visible — the delete did not silently succeed.
    expect(screen.getByText("Sales Dashboard")).toBeTruthy();
  });

  // Bug-9576 (R3-04, round-2 recheck): scanMut had no onError either.
  it("shows the server's error when the usage scan fails", async () => {
    mockEmptyPanel();
    scanMock.mockRejectedValue({
      response: { data: { detail: { message: "scan target unreachable" } } },
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Query Usage"));
    await user.click(screen.getByText("Run scan"));

    expect(await screen.findByText("scan target unreachable")).toBeTruthy();
  });

  it("switches to Query Usage tab", async () => {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({
      data: [
        {
          id: "r1",
          model_id: "m1",
          queried_table: "sales",
          query_user: "analyst@corp",
          query_text_hash: "abc",
          last_seen_at: "2026-01-01",
          hit_count: 42,
        },
      ],
      isLoading: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Query Usage"));
    await waitFor(() => {
      expect(screen.getByText("sales")).toBeTruthy();
      expect(screen.getByText("42")).toBeTruthy();
    });
  });

  it("allows a modeller to open their column usage and hides the tenant-wide audit", async () => {
    isTenantAdminMock.mockReturnValue(false);
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({ data: { total: 0, by_type: {} } });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel();
    expect(screen.queryByRole("tab", { name: "Query Usage" })).toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Column Usage" }));
    expect(screen.getByText("Column usage includes only your queries.")).toBeInTheDocument();
  });

  it("shows stable table attribution in the Column Usage tab", async () => {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });
    useColumnUsageMock.mockReturnValue({
      data: {
        model_id: "model-1",
        total_queries_parsed: 4,
        total_queries_skipped: 1,
        logs_available: 5,
        truncated: false,
        columns: [{
          table_name: "demo_data.orders",
          column_name: "region",
          query_count: 3,
          hit_count: 5,
          last_seen_at: "2026-08-01T12:00:00Z",
          ambiguous: false,
          candidate_tables: [],
        }],
      },
      isLoading: false,
      isError: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Column Usage"));

    expect(await screen.findByText("demo_data.orders")).toBeTruthy();
    expect(screen.getByText("4 query logs analysed; 1 legacy log could not be parsed.")).toBeVisible();
    expect(screen.getByText("region")).toBeTruthy();
    expect(screen.getByText("3")).toBeTruthy();
    expect(screen.getByText("5")).toBeTruthy();
  });

  // -------------------------------------------------------------------------
  // Incremental-scan reporting. The scan resumes from the newest usage already
  // recorded, so a second press legitimately finds nothing new. Reporting that
  // as "0 tables checked" reads as "this model is unused" — the opposite of the
  // question the panel exists to answer.
  // -------------------------------------------------------------------------

  function mockEmptyPanel() {
    useDownstreamAssetsMock.mockReturnValue({ data: [], isLoading: false });
    useDownstreamAssetSummaryMock.mockReturnValue({
      data: { total: 0, by_type: {} },
    });
    useGatewayQueryReferencesMock.mockReturnValue({ data: [], isLoading: false });
  }

  it("does not report an idle rescan as zero usage", async () => {
    mockEmptyPanel();
    scanMock.mockResolvedValue({
      references_upserted: 0,
      tables_matched: 0,
      columns_matched: 0,
      logs_scanned: 0,
      more_remaining: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Query Usage"));
    await user.click(screen.getByText("Run scan"));

    expect(
      await screen.findByText(/No query activity since the last scan/),
    ).toBeTruthy();
    expect(screen.queryByText(/0 tables checked/)).toBeNull();
  });

  it("tells the modeller when more log entries remain to scan", async () => {
    mockEmptyPanel();
    scanMock.mockResolvedValue({
      references_upserted: 12,
      tables_matched: 3,
      columns_matched: 9,
      logs_scanned: 5000,
      more_remaining: true,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Query Usage"));
    await user.click(screen.getByText("Run scan"));

    expect(
      await screen.findByText(/Read 5000 query log entries so far\. There may be more/),
    ).toBeTruthy();
  });

  it("says the window matched nothing rather than reporting zero usage", async () => {
    mockEmptyPanel();
    scanMock.mockResolvedValue({
      references_upserted: 0,
      tables_matched: 0,
      columns_matched: 0,
      logs_scanned: 1,
      more_remaining: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Query Usage"));
    await user.click(screen.getByText("Run scan"));

    expect(
      await screen.findByText(
        /Read 1 query log entry; it did not reference this model's tables/,
      ),
    ).toBeTruthy();
    // "0 tables checked" reads as "this model is unused" — the opposite answer.
    expect(screen.queryByText(/0 tables checked/)).toBeNull();
  });

  it("omits the continue prompt when the log is fully scanned", async () => {
    mockEmptyPanel();
    scanMock.mockResolvedValue({
      references_upserted: 12,
      tables_matched: 3,
      columns_matched: 9,
      logs_scanned: 120,
      more_remaining: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Query Usage"));
    await user.click(screen.getByText("Run scan"));

    expect(await screen.findByText(/3 tables checked/)).toBeTruthy();
    expect(screen.queryByText(/More remain/)).toBeNull();
  });

  it("warns when Column Usage only read part of the query log", async () => {
    mockEmptyPanel();
    useColumnUsageMock.mockReturnValue({
      data: {
        model_id: "model-1",
        total_queries_parsed: 4813,
        total_queries_skipped: 187,
        logs_available: 15670,
        truncated: true,
        columns: [],
      },
      isLoading: false,
      isError: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Column Usage"));

    // An empty column list plus no warning reads as "this model uses nothing".
    expect(
      await screen.findByText(
        /Only the most recent 5000 of 15670 query log entries were analysed/,
      ),
    ).toBeTruthy();
  });

  it("does not warn when Column Usage read the whole query log", async () => {
    mockEmptyPanel();
    useColumnUsageMock.mockReturnValue({
      data: {
        model_id: "model-1",
        total_queries_parsed: 12,
        total_queries_skipped: 0,
        logs_available: 12,
        truncated: false,
        columns: [],
      },
      isLoading: false,
      isError: false,
    });

    renderPanel();
    const user = userEvent.setup();
    await user.click(screen.getByText("Column Usage"));

    expect(await screen.findByText(/No column usage found/)).toBeTruthy();
    expect(screen.queryByText(/Only the most recent/)).toBeNull();
  });
});
