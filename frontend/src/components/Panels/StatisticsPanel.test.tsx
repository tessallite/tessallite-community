import { useBuilderStore } from "../../store/builderStore";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const { validateType, refresh, stats } = vi.hoisted(() => ({ validateType: vi.fn(), refresh: vi.fn(), stats: vi.fn() }));
vi.mock("react-router-dom", () => ({ useParams: () => ({ projectId: "project", modelId: "model" }) }));
vi.mock("../../auth/currentUser", () => ({ isTenantAdmin: () => true }));
vi.mock("../../api/hooks", () => ({ useSources: () => ({ data: [
  { id: "source", source_type: "query_connector", display_name: "Query source" },
], isLoading: false }) }));
vi.mock("../../api/client", () => ({ optimizerApiClient: {
  validateStatisticsSourceType: validateType,
  getSourceStatistics: stats,
  refreshSourceStatistics: refresh,
  updateTableStatsCadence: vi.fn(),
} }));
import StatisticsPanel from "./StatisticsPanel";

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><StatisticsPanel /></QueryClientProvider>);
  return client;
}

describe("StatisticsPanel capability", () => {
  beforeEach(() => {
    useBuilderStore.getState().setReadOnly(false);
    validateType.mockReset();
    refresh.mockReset();
    stats.mockReset();
    stats.mockResolvedValue({ tables: [], joins: [] });
  });

  it("explains unavailable diagnostics without requesting protected data", async () => {
    useBuilderStore.getState().setReadOnly(true);
    mount();
    expect(await screen.findByText("Optimizer diagnostics require model authoring access.")).toBeInTheDocument();
    expect(stats).not.toHaveBeenCalled();
    useBuilderStore.getState().setReadOnly(false);
  });

  it("shows the owner's unsupported reason and leaves Recompute disabled", async () => {
    validateType.mockResolvedValue({ source_type: "query_connector", supported: false, message: "Statistics are unavailable for this source type." });
    mount();
    await screen.findByText("Statistics are unavailable for this source type.");
    expect((screen.getByRole("button", { name: "Recompute" }) as HTMLButtonElement).disabled).toBe(true);
    expect(validateType).toHaveBeenCalledWith("query_connector");
    expect(refresh).not.toHaveBeenCalled();
  });

  it("enables Recompute after the owner confirms statistics are supported", async () => {
    validateType.mockResolvedValue({ source_type: "query_connector", supported: true, message: "Supported" });
    mount();
    const button = screen.getByRole("button", { name: "Recompute" });
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    await userEvent.setup().click(button);
    expect(await screen.findByRole("dialog")).toBeTruthy();
  });

  it("shows a capability load failure without offering a doomed refresh", async () => {
    validateType.mockRejectedValue(new Error("unavailable"));
    mount();
    await screen.findByText("Could not check whether this source supports statistics. Try again.");
    expect((screen.getByRole("button", { name: "Recompute" }) as HTMLButtonElement).disabled).toBe(true);
    expect(refresh).not.toHaveBeenCalled();
  });

  it.each([
    [false, "true"],
    [true, "false"],
  ])("offers a refresh schedule only where statistics are supported (supported=%s) - Bug-7087", async (supported, disabled) => {
    validateType.mockResolvedValue({ source_type: "query_connector", supported, message: "m" });
    stats.mockResolvedValue({
      tables: [{
        model_table_id: "t1", physical_name: "orders", row_count: 1, table_size_bytes: 1,
        refresh_cadence: "manual", last_refreshed_at: null, next_refresh_at: null, columns: [],
      }],
      joins: [],
    });
    mount();
    await screen.findByText("orders");
    await waitFor(() => expect(screen.getByRole("combobox", { name: /refresh schedule/i }).getAttribute("aria-disabled") ?? "false").toBe(disabled));
  });

  it("names each join by its endpoints and gives every schedule select its own label", async () => {
    validateType.mockResolvedValue({ source_type: "query_connector", supported: true, message: "Supported" });
    const table = (id: string, name: string) => ({
      model_table_id: id, physical_name: name, row_count: 1, table_size_bytes: 1,
      refresh_cadence: "manual", last_refreshed_at: null, next_refresh_at: null,
      last_error: null, columns: [],
    });
    const join = { selectivity: 0.5, left_distinct_count: 1, right_distinct_count: 1, match_ratio: 1 };
    stats.mockResolvedValue({
      tables: [{ ...table("t1", "public.orders"), row_count_estimated: true }, table("t2", "public.customers")],
      joins: [
        { ...join, join_id: "j1-0000-0000", left_table: "public.orders", left_column: "customer_id",
          right_table: "public.customers", right_column: "id", last_error: "Join probe timed out." },
        { ...join, join_id: "abcdef12-gone" },
      ],
    });
    mount();
    expect(await screen.findByText("public.orders.customer_id = public.customers.id")).toBeTruthy();
    expect(screen.getByText("abcdef12…")).toBeTruthy();
    expect(screen.getByText("estimated rows: 1")).toBeInTheDocument();
    expect(screen.getByText("Last refresh failed: Join probe timed out.").closest("tr"))
      .toHaveTextContent("public.orders.customer_id = public.customers.id");
    const labelIds = screen.getAllByText("Refresh Schedule", { selector: "label" }).map((l) => l.id);
    expect(labelIds).toHaveLength(2);
    expect(new Set(labelIds).size).toBe(2);
  });

  it("presents sampled column statistics as a sample, not as the whole table", async () => {
    validateType.mockResolvedValue({ source_type: "query_connector", supported: true, message: "Supported" });
    const column = (id: string, name: string, extra: object) => ({
      model_column_id: id, column_name: name, data_type: "text", null_ratio: 0,
      min_value: "a", max_value: "b", top_values: [], row_count: 100, ...extra,
    });
    const estimate = {
      distinct_count_estimated: true, row_count: 10, sample_rows: null, sample_covers_table: null,
    };
    const observed = "2025-01-01T00:00:00Z";
    const smallTable = {
      model_table_id: "t3", physical_name: "products", row_count: 10, table_size_bytes: 1,
      refresh_cadence: "manual", last_refreshed_at: observed, next_refresh_at: null, last_error: null,
    };
    stats.mockResolvedValue({
      tables: [{
        model_table_id: "t1", physical_name: "orders", row_count: 100, table_size_bytes: 1,
        refresh_cadence: "manual", last_refreshed_at: null, next_refresh_at: null, last_error: null,
        columns: [
          column("c1", "sampled_code", {
            distinct_count: 2, sample_rows: 2, sample_covers_table: false,
            computed_at: observed, last_error: "Column probe timed out.",
          }),
          column("c2", "full_code", { distinct_count: 40, sample_rows: 80, sample_covers_table: true }),
          column("c3", "older_code", { distinct_count: 5 }),
          column("c4", "catalogue", { distinct_count: 5000, row_count: 10000, distinct_count_estimated: true }),
          column("c5", "bounded", { distinct_count: 5000, sample_rows: 10000, sample_covers_table: false }),
          column("c6", "complete", { distinct_count: 5000, sample_rows: 10000, sample_covers_table: true }),
        ],
      }, {
        ...smallTable,
        columns: [
          column("c7", "retained_code", {
            ...estimate, distinct_count: 80, computed_at: observed, last_error: "Deadline exceeded.",
          }),
          column("c8", "initial_code", {
            ...estimate, distinct_count: 20, computed_at: null, last_error: "Sampling failed.",
          }),
          column("c9", "previous_sample", {
            row_count: 10, distinct_count: 4, sample_rows: 100, sample_covers_table: true,
            computed_at: observed, last_error: "Timeout.",
          }),
        ],
      }, {
        model_table_id: "t2", physical_name: "customers", row_count: 10, table_size_bytes: 1,
        refresh_cadence: "manual", last_refreshed_at: null, next_refresh_at: null, last_error: "Table timeout.",
        columns: [column("c10", "new_estimate", { ...estimate, row_count: null, distinct_count: 80 })],
      }],
      joins: [],
    });
    const client = mount();
    const user = userEvent.setup();
    const rowOf = async (name: string) => (await screen.findByText(name)).closest("tr") as HTMLElement;

    const sampled = await rowOf("sampled_code");
    expect(sampled.textContent).toContain("Last refresh failed: Column probe timed out.");
    expect(sampled.textContent).toContain("Sample: 2 rows");
    expect(sampled.textContent).toContain("≥ 2");
    // The share is over the two sampled rows, never 2 of the table's 100.
    expect(sampled.textContent).toContain("100.0%");
    expect(sampled.textContent).not.toContain("2.0%");
    await user.hover(within(sampled).getByText("100.0%"));
    const sampledTooltip = await screen.findByRole("tooltip");
    expect(sampledTooltip).toHaveTextContent("Previous statistics retained.");
    expect(sampledTooltip).toHaveTextContent("2 / 2 sampled rows");
    expect(sampledTooltip).toHaveTextContent("Last refresh failed: Column probe timed out.");
    await user.unhover(within(sampled).getByText("100.0%"));
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const full = await rowOf("full_code");
    expect(full.textContent).not.toContain("Last refresh failed");
    expect(full.textContent).not.toContain("Sample:");
    expect(full.textContent).toContain("50.0%");

    const older = await rowOf("older_code");
    expect(older.textContent).toContain("≈ 5.0%");
    const count = (5000).toLocaleString();
    const catalogue = await rowOf("catalogue");
    expect(catalogue).toHaveTextContent(`≈ ${count}`);
    expect(catalogue).toHaveTextContent("≈ 50.0%");
    expect(await rowOf("bounded")).toHaveTextContent(`≥ ${count}`);
    expect((await rowOf("complete")).textContent).toContain(count);
    expect(await rowOf("complete")).not.toHaveTextContent(/[≈≥]/);

    const retained = await rowOf("retained_code");
    expect(retained).toHaveTextContent("≈ 80");
    expect(retained).toHaveTextContent("Last refresh failed: Deadline exceeded.");
    const shareCell = (row: HTMLElement) => within(row).getAllByRole("cell")[3];
    expect(shareCell(await rowOf("new_estimate"))).toHaveTextContent("—");
    const unavailable = within(shareCell(retained)).getByText("—");
    await user.hover(unavailable);
    const explanation = await screen.findByRole("tooltip");
    expect(explanation).toHaveTextContent("Previous statistics retained.");
    expect(explanation).toHaveTextContent("Percentage unavailable");
    expect(explanation).not.toHaveTextContent(/800.0%|80 \/ 10/);
    await user.unhover(unavailable);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const initial = await rowOf("initial_code");
    expect(initial).toHaveTextContent("Last refresh failed: Sampling failed.");
    expect(shareCell(initial)).toHaveTextContent("—");
    const initialEstimate = within(initial).getByText("≈ 20");
    await user.hover(initialEstimate);
    const initialTooltip = await screen.findByRole("tooltip");
    expect(initialTooltip).toHaveTextContent("Sampling failed.");
    expect(initialTooltip).not.toHaveTextContent("Previous statistics retained.");
    await user.unhover(initialEstimate);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    expect(shareCell(await rowOf("previous_sample"))).toHaveTextContent("4.0%");

    // Replacing the failed column observation with a successful probe clears
    // the error presentation and shows the replacement values.
    stats.mockResolvedValue({
      tables: [{
        model_table_id: "t1", physical_name: "orders", row_count: 100, table_size_bytes: 1,
        refresh_cadence: "manual", last_refreshed_at: null, next_refresh_at: null, last_error: null,
        columns: [
          column("c1", "sampled_code", {
            distinct_count: 10, sample_rows: 100, sample_covers_table: true, last_error: null,
          }),
          column("c2", "full_code", { distinct_count: 40, sample_rows: 80, sample_covers_table: true }),
        ],
      }, {
        ...smallTable,
        columns: [
          column("c7", "retained_code", {
            ...estimate, distinct_count: 3, computed_at: "2025-01-02T00:00:00Z", last_error: null,
          }),
        ],
      }],
      joins: [],
    });
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["source-statistics", "source"] });
    });
    await waitFor(() => {
      const replacement = screen.getByText("retained_code").closest("tr") as HTMLElement;
      expect(replacement).not.toHaveTextContent("Last refresh failed");
      expect(shareCell(replacement)).toHaveTextContent("≈ 30.0%");
      const recovered = screen.getByText("sampled_code").closest("tr") as HTMLElement;
      expect(recovered.textContent).not.toContain("Last refresh failed");
      expect(recovered.textContent).not.toContain("Sample:");
      expect(recovered.textContent).not.toContain("≥");
      expect(within(recovered).getByText("10")).toBeInTheDocument();
      expect(within(recovered).getByText("10.0%")).toBeInTheDocument();
    });
  });

  it("uses singular and independent plural wording in column cardinality tooltips and sample chips", async () => {
    validateType.mockResolvedValue({ source_type: "query_connector", supported: true, message: "Supported" });
    const column = (id: string, name: string, extra: object) => ({
      model_column_id: id, column_name: name, data_type: "text", null_ratio: 0,
      min_value: "a", max_value: "b", top_values: [], row_count: 10, ...extra,
    });
    stats.mockResolvedValue({
      tables: [{
        model_table_id: "t1", physical_name: "orders", row_count: 10, table_size_bytes: 1,
        refresh_cadence: "manual", last_refreshed_at: null, next_refresh_at: null, last_error: null,
        columns: [
          column("c-exact-one", "exact_one", {
            distinct_count: 1, sample_rows: 1, sample_covers_table: true, row_count: 1,
          }),
          column("c-partial-mixed", "partial_mixed", {
            distinct_count: 1, sample_rows: 2, sample_covers_table: false, row_count: 10,
          }),
          column("c-partial-one", "partial_one", {
            distinct_count: 1, sample_rows: 1, sample_covers_table: false, row_count: 10,
          }),
          column("c-catalogue-mixed", "catalogue_mixed", {
            distinct_count: 1, row_count: 2, sample_rows: null, sample_covers_table: null,
            distinct_count_estimated: true,
          }),
        ],
      }],
      joins: [],
    });
    mount();
    const user = userEvent.setup();
    const rowOf = async (name: string) => (await screen.findByText(name)).closest("tr") as HTMLElement;

    const exactRow = await rowOf("exact_one");
    const exactDistinct = within(within(exactRow).getAllByRole("cell")[2]).getByText("1");
    await user.hover(exactDistinct);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("1 distinct value");
    expect(screen.getByRole("tooltip")).not.toHaveTextContent("1 distinct values");
    await user.unhover(exactDistinct);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const exactShare = within(within(exactRow).getAllByRole("cell")[3]).getByText("100.0%");
    await user.hover(exactShare);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("1 / 1 row");
    expect(screen.getByRole("tooltip")).not.toHaveTextContent("1 / 1 rows");
    await user.unhover(exactShare);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const partialMixed = await rowOf("partial_mixed");
    expect(partialMixed).toHaveTextContent("Sample: 2 rows");
    const mixedDistinct = within(within(partialMixed).getAllByRole("cell")[2]).getByText("≥ 1");
    await user.hover(mixedDistinct);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "At least 1 distinct value, observed in a sample of 2 rows. The whole table may hold more.",
    );
    await user.unhover(mixedDistinct);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const mixedShare = within(within(partialMixed).getAllByRole("cell")[3]).getByText("50.0%");
    await user.hover(mixedShare);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("1 / 2 sampled rows.");
    await user.unhover(mixedShare);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const partialOne = await rowOf("partial_one");
    const sampleChip = within(partialOne).getByText("Sample: 1 row");
    await user.hover(sampleChip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Distinct count, null %, min, max and top values describe a sample of 1 row, not the whole table.",
    );
    await user.unhover(sampleChip);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const partialOneShare = within(within(partialOne).getAllByRole("cell")[3]).getByText("100.0%");
    await user.hover(partialOneShare);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("1 / 1 sampled row.");
    await user.unhover(partialOneShare);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

    const catalogueMixed = await rowOf("catalogue_mixed");
    const catalogueShare = within(within(catalogueMixed).getAllByRole("cell")[3]).getByText("≈ 50.0%");
    await user.hover(catalogueShare);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The source catalogue estimates 1 distinct value across 2 rows.",
    );
  });
});
