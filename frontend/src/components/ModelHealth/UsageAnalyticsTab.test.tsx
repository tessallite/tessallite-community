import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Bug-7459: failed analytics requests must be shown as an explicit, retryable
// error rather than being silently collapsed into empty/zero "no activity"
// states. Mock the analytics API so individual endpoints can fail.
const summary = vi.fn();
const queryVolume = vi.fn();
const topMeasures = vi.fn();
const topAggregates = vi.fn();
const routingBreakdown = vi.fn();
const estimatedSavings = vi.fn();
const topUsers = vi.fn();

vi.mock("../../api/client", () => ({
  analyticsApi: {
    summary: (...a: unknown[]) => summary(...a),
    queryVolume: (...a: unknown[]) => queryVolume(...a),
    topMeasures: (...a: unknown[]) => topMeasures(...a),
    topAggregates: (...a: unknown[]) => topAggregates(...a),
    routingBreakdown: (...a: unknown[]) => routingBreakdown(...a),
    estimatedSavings: (...a: unknown[]) => estimatedSavings(...a),
    topUsers: (...a: unknown[]) => topUsers(...a),
  },
}));

import UsageAnalyticsTab from "./UsageAnalyticsTab";

function renderTab(canAuthor = false) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <UsageAnalyticsTab projectId="p1" modelId="m1" canAuthor={canAuthor} />
    </QueryClientProvider>,
  );
}

function resolveAllEmpty() {
  summary.mockResolvedValue({
    total_queries: 0,
    acceleration_rate: 0,
    aggregate_hit_rate: 0,
    top_measure: null,
    named_query_hits: 0,
    avg_route_execution_ms: null,
    avg_response_ms: null,
  });
  queryVolume.mockResolvedValue([]);
  topMeasures.mockResolvedValue([]);
  topAggregates.mockResolvedValue([]);
  routingBreakdown.mockResolvedValue([]);
  estimatedSavings.mockResolvedValue(null);
  topUsers.mockResolvedValue([]);
}

describe("UsageAnalyticsTab error vs empty (Bug-7459)", () => {
  beforeEach(() => {
    for (const fn of [
      summary, queryVolume, topMeasures, topAggregates,
      routingBreakdown, estimatedSavings, topUsers,
    ]) fn.mockReset();
  });

  it("labels the model-wide analytics as independent of View as scope", () => {
    resolveAllEmpty();
    renderTab();
    expect(screen.getByTestId("usage-analytics-model-wide")).toHaveTextContent(
      "Model-wide counts and rates cover all personas and fact groups",
    );
  });

  it("shows the top-level load-error banner when any query fails", async () => {
    resolveAllEmpty();
    routingBreakdown.mockRejectedValue(new Error("boom"));
    renderTab();
    expect(
      await screen.findByTestId("usage-analytics-load-error"),
    ).toBeInTheDocument();
  });

  it("does NOT show the load-error banner when all queries succeed (even if empty)", async () => {
    resolveAllEmpty();
    renderTab();
    // wait for content to settle
    await screen.findByText("Usage Analytics");
    await waitFor(() =>
      expect(routingBreakdown).toHaveBeenCalled(),
    );
    expect(
      screen.queryByTestId("usage-analytics-load-error"),
    ).not.toBeInTheDocument();
  });

  it("renders a dash (not fabricated zeros) for summary cards when the summary read fails", async () => {
    resolveAllEmpty();
    summary.mockRejectedValue(new Error("summary down"));
    renderTab();
    // The banner appears, and the summary values must be "—", never "0" / "0%".
    expect(
      await screen.findByTestId("usage-analytics-load-error"),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText("0%")).not.toBeInTheDocument();
    });
    // At least one dash is shown where a summary value would be.
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });
});

it("shows a distinct label and count for each reported route", async () => {
  resolveAllEmpty();
  routingBreakdown.mockResolvedValue([
    { route_type: "source", count: 1, pct: 10 },
    { route_type: "raw", count: 1, pct: 10 },
    { route_type: "aggregate", count: 2, pct: 20 },
    { route_type: "pocket", count: 1, pct: 10 },
    { route_type: "named_query", count: 1, pct: 10 },
    { route_type: "composite", count: 1, pct: 10 },
    { route_type: "cache", count: 3, pct: 30 },
  ]);
  renderTab();
  expect(await screen.findByText("Source: 1 (10%)")).toBeInTheDocument();
  expect(screen.getByText("Raw detail: 1 (10%)")).toBeInTheDocument();
  expect(screen.getByText("Aggregation: 2 (20%)")).toBeInTheDocument();
  expect(screen.getByText("Pocket: 1 (10%)")).toBeInTheDocument();
  expect(screen.getByText("Named Query: 1 (10%)")).toBeInTheDocument();
  expect(screen.getByText("Composite query: 1 (10%)")).toBeInTheDocument();
  expect(screen.getByText("Short memory cache: 3 (30%)")).toBeInTheDocument();
  const colors = ["Source: 1 (10%)", "Raw detail: 1 (10%)", "Aggregation: 2 (20%)", "Pocket: 1 (10%)",
    "Named Query: 1 (10%)", "Composite query: 1 (10%)", "Short memory cache: 3 (30%)"].map(
    (label) => getComputedStyle(screen.getByTitle(label)).backgroundColor,
  );
  expect(new Set(colors).size).toBe(colors.length);
});

it("labels the route-execution average for what it is and shows Named Query serves (Bug-9412)", async () => {
  resolveAllEmpty();
  summary.mockResolvedValue({
    total_queries: 10,
    acceleration_rate: 50,
    aggregate_hit_rate: 40,
    top_measure: null,
    named_query_hits: 4,
    avg_route_execution_ms: 12.5,
  });
  renderTab();
  const exec = await screen.findByText("Avg route execution");
  expect(exec.parentElement).toHaveTextContent("Avg route execution12.5 ms");
  expect(screen.getByText("Named Query serves").parentElement).toHaveTextContent(
    "Named Query serves4",
  );
});

it("shows the measured end-to-end response time next to route execution (Bug-9127)", async () => {
  resolveAllEmpty();
  summary.mockResolvedValue({
    total_queries: 10,
    acceleration_rate: 50,
    aggregate_hit_rate: 40,
    top_measure: null,
    named_query_hits: 0,
    avg_route_execution_ms: 12.5,
    avg_response_ms: 840.2,
  });
  renderTab();
  const resp = await screen.findByText("Avg response");
  expect(resp.parentElement).toHaveTextContent("Avg response840.2 ms");
  expect(screen.getByText("Avg route execution").parentElement).toHaveTextContent(
    "Avg route execution12.5 ms",
  );
});

it("lets a viewer read the routing counts without loading identities or inventory", async () => {
  localStorage.removeItem("user_role");
  resolveAllEmpty();
  routingBreakdown.mockResolvedValue([{ route_type: "aggregate", count: 2, pct: 100 }]);
  renderTab();
  expect(await screen.findByText("Aggregation: 2 (100%)")).toBeInTheDocument();
  expect(topAggregates).not.toHaveBeenCalled();
  expect(topUsers).not.toHaveBeenCalled();
  expect(topMeasures).not.toHaveBeenCalled();
  expect(estimatedSavings).not.toHaveBeenCalled();
});

it("shows a measured loss and a separate dated pre-build estimate", async () => {
  resolveAllEmpty();
  const baseline = "2026-03-01T12:00:00Z";
  estimatedSavings.mockResolvedValue({
    total_queries: 4,
    accelerated_queries: 3,
    time_savings: {
      accelerated_runs: 2,
      measured: { amount: -250, matched_runs: 1 },
      estimated: { amount: 800, matched_runs: 1, baseline_from: baseline, baseline_to: baseline },
    },
  });
  renderTab(true);
  expect(await screen.findByText("−250 ms")).toBeInTheDocument();
  expect(screen.getByText("3 / 4")).toBeInTheDocument();
  expect(screen.getByText("Same-period source comparisons for 1 of 2 accelerated runs.")).toBeInTheDocument();
  expect(screen.getByText("800 ms")).toBeInTheDocument();
  expect(screen.getByText(`Pre-build baseline ${new Date(baseline).toLocaleDateString()}. Covers 1 accelerated run.`)).toBeInTheDocument();
});
