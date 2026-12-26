import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import type { AggregateDefinition, AggregateROI } from "../../api/types";
import en, { I18nContext, loadLocale } from "../../i18n";
import AggregateCard from "./AggregateCard";

vi.mock("../../api/client", async (original) => {
  const client = await original<typeof import("../../api/client")>();
  return { ...client, modelsApi: { ...client.modelsApi, get: async () => ({}) } };
});

const BASE_AGG: AggregateDefinition = {
  id: "agg-1",
  physical_table_name: "agg_sales_region",
  grain: ["region"],
  grain_physical_cols: null,
  invalid_reason: null,
  measure_names: ["revenue"],
  status: "fresh",
  include_quantiles: false,
  include_stats: false,
  estimated_hit_rate: null,
  creation_reason: "manual",
  rationale: null,
  is_stale: false,
  protected: true,
  created_at: "2026-06-13T00:00:00Z",
  retired_at: null,
};

function renderCard(agg: AggregateDefinition, roi?: AggregateROI, messages = en) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
        <AggregateCard
          agg={agg}
          projectId="project-1"
          modelId="model-1"
          roi={roi}
          onEdit={() => undefined}
          onDelete={() => undefined}
        />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("AggregateCard row count feedback (Bug-10285)", () => {
  it("shows the available recorded source count, stored count and labelled ratio", () => {
    renderCard({ ...BASE_AGG, source_row_count: 100_000, agg_row_count: 99_999 });
    expect(screen.getByText("Source rows: 100,000")).toBeInTheDocument();
    expect(screen.getByText("Stored rows: 99,999")).toBeInTheDocument();
    expect(screen.getByText("Stored / source rows: 99.999%")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    [null, 12, "Unavailable", "12"],
    [20, null, "20", "Unavailable"],
    [0, 0, "0", "0"],
  ])("keeps unknown or zero source ratios unavailable (%s, %s)", (source, stored, sourceText, storedText) => {
    renderCard({ ...BASE_AGG, source_row_count: source, agg_row_count: stored });
    expect(screen.getByText(`Source rows: ${sourceText}`)).toBeInTheDocument();
    expect(screen.getByText(`Stored rows: ${storedText}`)).toBeInTheDocument();
    expect(screen.getByText("Stored / source rows: Unavailable")).toBeInTheDocument();
  });

  it("shows a zero stored-row ratio when the source count is positive", () => {
    renderCard({ ...BASE_AGG, source_row_count: 20, agg_row_count: 0 });
    expect(screen.getByText("Stored / source rows: 0%")).toBeInTheDocument();
  });
});

describe("AggregateCard predictive validation badge", () => {
  it("shows a validated badge for predictive aggregates validated by feedback", () => {
    renderCard({
      ...BASE_AGG,
      creation_reason: "predictive",
      predictive_validated_at: "2026-06-13T10:00:00Z",
    });

    expect(screen.getByTestId("agg-predictive-validated-agg-1")).toBeInTheDocument();
    expect(screen.getByText("Validated")).toBeInTheDocument();
  });

  it("does not show the badge for manual aggregates", () => {
    renderCard({
      ...BASE_AGG,
      predictive_validated_at: "2026-06-13T10:00:00Z",
    });

    expect(screen.queryByTestId("agg-predictive-validated-agg-1")).not.toBeInTheDocument();
  });
});

describe("AggregateCard health chip (Task 4)", () => {
  it("marks active and disabled rows healthy with a status chip", () => {
    const { unmount } = renderCard({ ...BASE_AGG, status: "fresh", health: "healthy" });
    const activeChip = screen.getByTestId("agg-health-agg-1");
    expect(activeChip).toHaveAttribute("data-health", "healthy");
    expect(activeChip).toHaveTextContent("Active");
    unmount();

    renderCard({ ...BASE_AGG, status: "disabled", health: "healthy" });
    const disabledChip = screen.getByTestId("agg-health-agg-1");
    expect(disabledChip).toHaveAttribute("data-health", "healthy");
    expect(disabledChip).toHaveTextContent("Disabled");
  });

  it.each([
    ["pending", "Pending first build"],
    ["invalid", "Needs attention"],
    ["retired", "Retired"],
    // Bug-10507: the rest of the shared status vocabulary gets a real label.
    ["stale", "Outdated"],
    ["invalidating", "Refreshing"],
    ["failed", "Last build failed"],
  ] as const)("marks %s rows unhealthy and visible with the right label", (status, label) => {
    // is_stale is set independently of status by the backend; the lifecycle
    // label must win over Outdated.
    renderCard({
      ...BASE_AGG,
      status,
      is_stale: true,
      health: "unhealthy",
      invalid_reason: status === "invalid" ? "grain dimension no longer exists" : null,
      retired_at: status === "retired" ? "2026-06-14T00:00:00Z" : null,
    });
    const chip = screen.getByTestId("agg-health-agg-1");
    expect(chip).toHaveAttribute("data-health", "unhealthy");
    expect(chip).toHaveTextContent(label);
  });

  it("shows why an aggregate that no longer fits the model is disabled", () => {
    // Disabled by the system: unhealthy, labelled Disabled (never Outdated,
    // because it is not rebuilt while disabled), with the reason on the card.
    renderCard({
      ...BASE_AGG,
      status: "disabled",
      is_stale: true,
      health: "unhealthy",
      invalid_reason: "A referenced measure was deleted",
    });
    const chip = screen.getByTestId("agg-health-agg-1");
    expect(chip).toHaveAttribute("data-health", "unhealthy");
    expect(chip).toHaveTextContent("Disabled");
    expect(screen.getByText("A referenced measure was deleted")).toBeInTheDocument();
    expect(screen.getByText(/serves again when the model is corrected/)).toBeInTheDocument();
  });

  it("names the grain keys a healthy aggregate can never match (Bug-13269)", () => {
    renderCard({ ...BASE_AGG, health: "healthy", unresolved_grain_keys: ["business_date_year"] });
    expect(screen.getByTestId("agg-health-agg-1")).toHaveAttribute("data-health", "healthy");
    expect(screen.getByText(/Queries grouped by business_date_year cannot use this aggregate/)).toBeInTheDocument();
  });

  it("falls back to status when the backend health field is absent", () => {
    renderCard({ ...BASE_AGG, status: "pending", health: undefined });
    expect(screen.getByTestId("agg-health-agg-1")).toHaveAttribute("data-health", "unhealthy");
  });

  it("marks an active-but-stale row unhealthy and labels it Outdated", () => {
    // Backend reports health=unhealthy for an active stale aggregate (not
    // routable until rebuilt); the card shows the Outdated label.
    renderCard({ ...BASE_AGG, status: "fresh", is_stale: true, health: "unhealthy" });
    const chip = screen.getByTestId("agg-health-agg-1");
    expect(chip).toHaveAttribute("data-health", "unhealthy");
    expect(chip).toHaveTextContent("Outdated");
  });

  it("derives unhealthy from is_stale when the backend health field is absent", () => {
    renderCard({ ...BASE_AGG, status: "fresh", is_stale: true, health: undefined });
    expect(screen.getByTestId("agg-health-agg-1")).toHaveAttribute("data-health", "unhealthy");
  });
});

describe("AggregateCard savings estimates", () => {
  it("preserves a loss when pricing same-period measurements", () => {
    renderCard(BASE_AGG, {
      aggregate_id: "agg-1", physical_table_name: "agg_sales_region", status: "fresh",
      hit_count: 3, storage_bytes: null, agg_row_count: null,
      estimated_saving_per_day: -12345.6789, storage_efficiency: null, roi_score: null,
      daily_cost_savings: {
        accelerated_runs: 1,
        measured: { amount: -12345.6789, matched_runs: 1, baseline_from: null, baseline_to: null },
        estimated: null,
      },
    });
    expect(screen.getByText("Cost estimate -12,345.68/day")).toBeInTheDocument();
  });

  it("shows a modeller hold without claiming serving savings", () => {
    renderCard({ ...BASE_AGG, status: "disabled", last_refreshed_at: null }, {
      aggregate_id: "agg-1", physical_table_name: "agg_sales_region", status: "disabled",
      hit_count: 3, storage_bytes: null, agg_row_count: null,
      estimated_saving_per_day: 12345.6789, storage_efficiency: 2, roi_score: 2,
      daily_cost_savings: {
        accelerated_runs: 1,
        measured: { amount: 12345.6789, matched_runs: 1, baseline_from: null, baseline_to: null },
        estimated: null,
      },
    });
    expect(screen.getByLabelText("Held by the modeller. This aggregate serves no queries.")).toBeInTheDocument();
    expect(screen.queryByText(/Cost estimate/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Usage score/)).not.toBeInTheDocument();
  });

  it("uses singular and plural total-hit wording while preserving the hits/MB ratio unit", async () => {
    const user = userEvent.setup();
    const first = renderCard(BASE_AGG, {
      aggregate_id: "agg-1",
      physical_table_name: "agg_sales_region",
      status: "fresh",
      hit_count: 1,
      storage_bytes: 512 * 1024,
      agg_row_count: 10,
      estimated_saving_per_day: null,
      storage_efficiency: 2,
      roi_score: 2,
      daily_cost_savings: {
        accelerated_runs: 1,
        measured: null,
        estimated: {
          amount: 12.5,
          matched_runs: 1,
          baseline_from: "2026-06-01T00:00:00Z",
          baseline_to: "2026-06-07T00:00:00Z",
        },
      },
    });
    const scoreChip = screen.getByText("Score 2");
    await user.hover(scoreChip);
    const scoreTooltip = await screen.findByRole("tooltip");
    expect(scoreTooltip).toHaveTextContent("Storage efficiency: 2 hits/MB — 1 total hit");
    expect(scoreTooltip).not.toHaveTextContent("1 total hits");
    await user.unhover(scoreChip);

    const estimateChip = screen.getByText("Pre-build cost estimate 12.50/day");
    await user.hover(estimateChip);
    const estimateTooltip = await screen.findByRole("tooltip");
    expect(estimateTooltip).toHaveTextContent("Covers 1 accelerated run.");
    expect(estimateTooltip).not.toHaveTextContent("1 accelerated runs");
    await user.unhover(estimateChip);
    first.unmount();

    renderCard(BASE_AGG, {
      aggregate_id: "agg-1",
      physical_table_name: "agg_sales_region",
      status: "fresh",
      hit_count: 3,
      storage_bytes: 512 * 1024,
      agg_row_count: 10,
      estimated_saving_per_day: null,
      storage_efficiency: 2,
      roi_score: 2,
    });
    await user.hover(screen.getByText("Score 2"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Storage efficiency: 2 hits/MB — 3 total hits",
    );
  });
});

it.each([1, 3])("distinguishes storage efficiency from %i total hits in German", async (hit_count) => {
  renderCard(BASE_AGG, {
    aggregate_id: "agg-1", physical_table_name: "agg_sales_region", status: "fresh",
    hit_count, storage_bytes: hit_count * 512 * 1024, agg_row_count: 10,
    estimated_saving_per_day: null, storage_efficiency: 2, roi_score: 2,
  }, await loadLocale("de"));
  await userEvent.hover(screen.getByText("Wert 2"));
  expect(await screen.findByRole("tooltip")).toHaveTextContent(
    `Speichereffizienz: 2 Treffer/MB — ${hit_count} Treffer insgesamt`,
  );
});
