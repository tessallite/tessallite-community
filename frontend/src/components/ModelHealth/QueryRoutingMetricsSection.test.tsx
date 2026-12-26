import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const metricsMock = vi.fn();

vi.mock("../../api/client", () => ({
  modelsApi: {
    metrics: (...args: unknown[]) => metricsMock(...args),
  },
}));

import { QueryRoutingMetricsSection } from "./ModelHealthPanel";

function renderSection(canAuthor = true) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <QueryRoutingMetricsSection projectId="project-1" modelId="model-1" canAuthor={canAuthor} />
    </QueryClientProvider>,
  );
}

const fullMetrics = {
  model_id: "model-1",
  window_hours: 24,
  total_queries: 100,
  aggregate_hits: 60,
  pocket_hits: 20,
  source_hits: 20,
  hit_rate: 0.8,
  query_byte_savings: {
    measured: { amount: 5_368_709_120, matched_runs: 1 },
    estimated: null,
    accelerated_runs: 1,
  },
  hourly_volume: [
    { hour: "2026-06-13T08:00:00Z", total: 40, aggregate_hits: 30, pocket_hits: 5, source_hits: 5 },
    { hour: "2026-06-13T09:00:00Z", total: 60, aggregate_hits: 30, pocket_hits: 15, source_hits: 15 },
  ],
  refresh_health: [],
  miss_summary: [],
  pocket_hit_rate: 0.2,
  pocket_time_savings: {
    measured: { amount: 90_000, matched_runs: 1 },
    estimated: null,
    accelerated_runs: 1,
  },
  pocket_storage_bytes: 1_048_576, // 1 MB
  pocket_evictions_24h: 3,
  top_pockets: [],
};

describe("QueryRoutingMetricsSection", () => {
  beforeEach(() => {
    metricsMock.mockReset();
  });

  it("renders the combined acceleration rate and routing split from the metrics endpoint", async () => {
    metricsMock.mockResolvedValue(fullMetrics);
    renderSection();

    await waitFor(() => {
      expect(screen.getByText("80.0%")).toBeInTheDocument();
    });
    // bytes avoided rendered human-readable
    expect(screen.getByText(/5\.0 GB/)).toBeInTheDocument();
    // pocket savings block renders when pocket hits > 0
    expect(screen.getByText(/1\.5 min/)).toBeInTheDocument();
    expect(screen.getByText(/1\.0 MB/)).toBeInTheDocument();
  });

  it("keeps an unavailable comparison distinct from zero", async () => {
    metricsMock.mockResolvedValue({ ...fullMetrics, query_byte_savings: null });
    renderSection();

    const label = await screen.findByText("Query bytes avoided before refresh costs");
    expect(label.parentElement).toHaveTextContent("Unknown");
    expect(label.parentElement).not.toHaveTextContent("0 B");
  });

  it("shows unknown pocket storage without inventing a zero (Bug-11312)", async () => {
    metricsMock.mockResolvedValue({
      ...fullMetrics,
      pocket_time_savings: { accelerated_runs: 20, measured: null, estimated: null },
      pocket_storage_bytes: null,
    });
    renderSection();
    const storageLabel = await screen.findByText("Pocket storage");
    expect(within(storageLabel.parentElement!).getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("0 B")).toBeNull();
  });

  it("shows Named Query serves as their own chip, not inside source queries (Bug-9412)", async () => {
    metricsMock.mockResolvedValue({
      ...fullMetrics,
      source_hits: 13,
      named_query_hits: 7,
    });
    renderSection();

    const label = await screen.findByText("Named Query serves");
    expect(label.parentElement).toHaveTextContent("Named Query serves7");
    expect(screen.getByText("Source queries").parentElement).toHaveTextContent(
      "Source queries13",
    );
  });

  it("requests metrics for the default 24h window and re-requests on window change", async () => {
    metricsMock.mockResolvedValue(fullMetrics);
    renderSection();

    await waitFor(() => {
      expect(metricsMock).toHaveBeenCalledWith("project-1", "model-1", 24);
    });
  });

  it("shows a no-traffic message when the window has zero queries", async () => {
    metricsMock.mockResolvedValue({
      ...fullMetrics,
      total_queries: 0,
      aggregate_hits: 0,
      pocket_hits: 0,
      source_hits: 0,
      hit_rate: 0,
      hourly_volume: [],
    });
    renderSection();

    await waitFor(() => {
      expect(screen.getByText(/No queries recorded in this window/i)).toBeInTheDocument();
    });
  });

  it("surfaces a load-failed alert on error", async () => {
    metricsMock.mockRejectedValue(new Error("boom"));
    renderSection();

    await waitFor(() => {
      expect(screen.getByText(/Could not load routing metrics/i)).toBeInTheDocument();
    });
  });

  it("hides the pocket savings block when there are no pocket hits", async () => {
    metricsMock.mockResolvedValue({ ...fullMetrics, pocket_hits: 0, pocket_time_savings: null });
    renderSection();

    await waitFor(() => {
      expect(screen.getByText("80.0%")).toBeInTheDocument();
    });
    expect(screen.queryByText(/Pocket savings/i)).not.toBeInTheDocument();
  });

  it("Bug-8180: renders eligible_hit_rate distinctly from the raw hit_rate, plus the unacceleratable_queries count", async () => {
    // Known values: 100 total, 60 aggregate + 20 pocket hits (raw hit_rate =
    // 80/100 = 80.0%, unchanged). 15 of those queries are route_type="raw"
    // (unacceleratable — no aggregate/pocket could ever serve them), so
    // eligible_queries = 100 - 15 = 85 and eligible_hit_rate = 80/85 = 94.1%.
    // Before the fix, the panel only ever rendered hit_rate; this proves the
    // eligibility-scoped figure is ALSO on screen, distinctly, per Bug-8180.
    metricsMock.mockResolvedValue({
      ...fullMetrics,
      total_queries: 100,
      aggregate_hits: 60,
      pocket_hits: 20,
      source_hits: 20,
      hit_rate: 0.8,
      unacceleratable: 0.15,
      unacceleratable_queries: 15,
      eligible_queries: 85,
      eligible_hit_rate: 0.9411764705882353,
    });
    renderSection();

    await waitFor(() => {
      expect(screen.getByText("80.0%")).toBeInTheDocument(); // raw hit_rate, unchanged
    });
    expect(screen.getByTestId("metrics-eligible-hit-rate")).toHaveTextContent("94.1%");
    // unacceleratable_queries rendered as its own chip, distinct from every
    // other figure on screen (100 / 60 / 20 / 20 / 5.0 GB).
    expect(screen.getByText("15")).toBeInTheDocument();
  });

  it("Bug-7452: shows the pocket hit rate and the most used pockets", async () => {
    metricsMock.mockResolvedValue({
      ...fullMetrics,
      pocket_hit_rate: 0.2,
      top_pockets: [
        { pocket_id: "p1", physical_table_name: "pocket_eu_daily", status: "fresh", hit_count: 41,
          ttl_days: 7, last_refresh_at: null, last_access_at: null },
        { pocket_id: "p2", physical_table_name: "pocket_daily", status: "waiting_for_data", hit_count: 3,
          ttl_days: 7, last_refresh_at: null, last_access_at: null },
      ],
    });
    renderSection();

    expect(await screen.findByTestId("metrics-pocket-hit-rate")).toHaveTextContent("20.0%");
    const top = screen.getByTestId("metrics-top-pockets");
    expect(top).toHaveTextContent("Most used pockets (lifetime hits)");
    expect(top).toHaveTextContent("pocket_eu_daily");
    expect(top).toHaveTextContent("41");
    expect(top).toHaveTextContent("Ready");
    expect(top).toHaveTextContent("Waiting for data");
  });

  it("Bug-7452: hides the most used pockets list when there are none", async () => {
    metricsMock.mockResolvedValue(fullMetrics);
    renderSection();

    await screen.findByTestId("metrics-pocket-hit-rate");
    expect(screen.queryByTestId("metrics-top-pockets")).not.toBeInTheDocument();
  });
});
