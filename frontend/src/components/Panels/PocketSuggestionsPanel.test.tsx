import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PocketSuggestionsPanel from "./PocketSuggestionsPanel";

const suggestions = vi.fn();
vi.mock("../../api/client", () => ({
  optimizerApiClient: { getPocketSuggestions: (...args: unknown[]) => suggestions(...args) },
}));

function renderPanel(onCreate?: (sql: string) => void) {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PocketSuggestionsPanel modelId="model-1" onCreate={onCreate} />
    </QueryClientProvider>,
  );
}

describe("Pocket storage admission display (Bug-11312)", () => {
  it("waits for measured usage under a finite budget without showing zero usage", async () => {
    suggestions.mockResolvedValue({ suggestions: [], budget_bytes: 1000, used_bytes: null, remaining_bytes: null });
    renderPanel();
    expect(await screen.findByText(/Wait for measured sizes/)).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByText(/0 B used/)).toBeNull();
  });

  it("retains unlimited behavior while labelling unavailable usage", async () => {
    suggestions.mockResolvedValue({ suggestions: [], budget_bytes: null, used_bytes: null, remaining_bytes: null });
    renderPanel();
    expect(await screen.findByText("No storage budget limit configured.")).toBeInTheDocument();
    expect(screen.getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText(/Wait for measured sizes/)).toBeNull();
  });

  it("labels a suggestion under a finite budget with unknown usage as usage unknown, not over budget", async () => {
    suggestions.mockResolvedValue({
      suggestions: [{
        predicate_set_hash: "h1", predicates: [], sample_measures: [], demand_count: 3,
        estimated_size_bytes: 128, estimated_rows: 1, planning_reason: "accepted", status: "hinted",
        defining_sql: "SELECT 1", budget_detail: "Pocket storage usage is unknown.",
      }],
      budget_bytes: 1000, used_bytes: null, remaining_bytes: null,
    });
    renderPanel(() => undefined);
    expect(await screen.findByText("Usage unknown")).toBeInTheDocument();
    expect(screen.queryByText("Over budget.")).toBeNull();
    expect(screen.getByRole("button", { name: /create/i })).toBeDisabled();
  });
});


it("carries a suggestion's fact group into the authoring drawer", async () => {
  // Bug-13031: identical predicates in different groups are separate slices.
  suggestions.mockResolvedValue({
    suggestions: [{fact_group_id: "sales", predicate_set_hash: "h1", predicates: [],
      sample_measures: [], demand_count: 3, estimated_size_bytes: 128,
      estimated_rows: 1, planning_reason: "accepted", status: "suggested",
      defining_sql: "SELECT * FROM model", budget_detail: "Fits."}],
    budget_bytes: null, used_bytes: 0, remaining_bytes: null,
  });
  const create = vi.fn();
  renderPanel(create);
  fireEvent.click(await screen.findByRole("button", {name: /create/i}));
  expect(create).toHaveBeenCalledWith("SELECT * FROM model", "sales");
});
