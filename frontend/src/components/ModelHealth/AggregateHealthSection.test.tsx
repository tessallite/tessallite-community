import { describe, it, expect, vi, beforeEach } from "vitest";
import type { ReactNode } from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const listMock = vi.fn();
const getPredictivePreviewMock = vi.fn();
const alertsListMock = vi.fn();

vi.mock("../../api/client", () => ({
  aggregatesApi: { list: (...a: unknown[]) => listMock(...a) },
  alertsApi: { list: (...a: unknown[]) => alertsListMock(...a) },
  optimizerApiClient: {
    getPredictivePreview: (...a: unknown[]) => getPredictivePreviewMock(...a),
  },
}));

import {
  AggregateHealthSection,
  DisabledAggregatesSection,
  SharedCalculationsSection,
} from "./ModelHealthPanel";

function agg(
  id: string,
  status: string,
  health?: "healthy" | "unhealthy",
  is_stale = false,
) {
  return {
    id,
    physical_table_name: `agg_${id}`,
    grain: [],
    grain_physical_cols: null,
    invalid_reason: null,
    measure_names: [],
    status,
    health,
    include_quantiles: false,
    estimated_hit_rate: null,
    creation_reason: "demand",
    rationale: null,
    is_stale,
    created_at: "2026-06-15T00:00:00Z",
    retired_at: null,
  };
}

function renderSection() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AggregateHealthSection projectId="p1" modelId="m1" />
    </QueryClientProvider>,
  );
}

describe("AggregateHealthSection", () => {
  beforeEach(() => {
    listMock.mockReset();
    getPredictivePreviewMock.mockReset();
    getPredictivePreviewMock.mockResolvedValue({
      candidates: [],
      had_stats: true,
    });
  });

  // Each SummaryChip renders its label and value as sibling Typography nodes
  // inside one Box, so scope the value lookup to the label's parent — the
  // pending/invalid/retired counts are all "1" and would otherwise be ambiguous.
  function chipValue(label: string): string {
    const parent = screen.getByText(label).parentElement as HTMLElement;
    // The value is the other text node in the box (the non-label one).
    const texts = within(parent)
      .getAllByText(/^\d+$/)
      .map((n) => n.textContent ?? "");
    return texts[0] ?? "";
  }

  it("computes healthy/pending/invalid/retired/unhealthy counts, not just labels", async () => {
    listMock.mockResolvedValue([
      agg("a", "fresh", "healthy"),
      agg("b", "disabled", "healthy"),
      agg("c", "pending", "unhealthy"),
      agg("d", "invalid", "unhealthy"),
      agg("e", "retired", "unhealthy"),
    ]);

    renderSection();

    // Pending-rebuild explanatory note appears because a pending agg exists.
    await waitFor(() =>
      expect(screen.getByText(/awaiting rebuild/i)).toBeInTheDocument(),
    );
    // Healthy = active + disabled = 2; unhealthy total = pending+invalid+retired = 3.
    expect(chipValue("Healthy")).toBe("2");
    expect(chipValue("Pending rebuild")).toBe("1");
    expect(chipValue("Invalid")).toBe("1");
    expect(chipValue("Retired")).toBe("1");
    expect(chipValue("Unhealthy total")).toBe("3");
    expect(getPredictivePreviewMock).not.toHaveBeenCalled();
  });

  it("derives health from status when the backend health field is absent", async () => {
    listMock.mockResolvedValue([
      agg("a", "fresh"),
      agg("b", "disabled"),
      agg("c", "pending"),
    ]);
    renderSection();
    await waitFor(() => expect(screen.getByText("Healthy")).toBeInTheDocument());
    expect(chipValue("Healthy")).toBe("2");
    expect(chipValue("Unhealthy total")).toBe("1");
  });

  it("counts an active-but-stale aggregate as Outdated, not Healthy", async () => {
    listMock.mockResolvedValue([
      agg("a", "fresh", "healthy"),
      agg("b", "fresh", "unhealthy", true), // stale -> outdated, not serving
      agg("c", "pending", "unhealthy"),
    ]);
    renderSection();
    await waitFor(() => expect(screen.getByText("Outdated")).toBeInTheDocument());
    expect(chipValue("Healthy")).toBe("1");
    expect(chipValue("Outdated")).toBe("1");
    expect(chipValue("Pending rebuild")).toBe("1");
    // Unhealthy total = stale + pending = 2 (not just the pending status count).
    expect(chipValue("Unhealthy total")).toBe("2");
  });

  it("Bug-10507: counts stale, refreshing and failed aggregates as Outdated so the breakdown sums", async () => {
    listMock.mockResolvedValue([
      agg("a", "fresh"),
      agg("b", "stale"),
      agg("c", "invalidating"),
      agg("d", "failed"),
      agg("e", "fresh", undefined, true),
    ]);
    renderSection();
    await waitFor(() => expect(screen.getByText("Outdated")).toBeInTheDocument());
    expect(chipValue("Healthy")).toBe("1");
    expect(chipValue("Outdated")).toBe("4");
    expect(chipValue("Unhealthy total")).toBe("4");
  });

  it("shows the empty message when there are no aggregates and stats exist", async () => {
    listMock.mockResolvedValue([]);
    getPredictivePreviewMock.mockResolvedValue({
      candidates: [],
      had_stats: true,
    });
    renderSection();
    await waitFor(() =>
      expect(screen.getByText(/no aggregates yet/i)).toBeInTheDocument(),
    );
    expect(getPredictivePreviewMock).toHaveBeenCalledWith("m1");
  });

  it("shows waiting-for-stats when the empty list has had_stats=false (Bug-9408)", async () => {
    listMock.mockResolvedValue([]);
    getPredictivePreviewMock.mockResolvedValue({
      candidates: [],
      had_stats: false,
    });
    renderSection();
    await waitFor(() =>
      expect(
        screen.getByText(/waiting for source statistics/i),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText(/no aggregates yet/i)).not.toBeInTheDocument();
  });
});

function renderWith(node: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{node}</QueryClientProvider>);
}

describe("DisabledAggregatesSection", () => {
  beforeEach(() => listMock.mockReset());

  it("lists only the aggregates disabled for not fitting, each with its reason and what to do", async () => {
    listMock.mockResolvedValue([
      agg("serving", "fresh", "healthy"),
      // Switched off by a modeller: no reason, not a fault.
      agg("off", "disabled", "healthy"),
      {
        ...agg("unfit", "disabled", "unhealthy"),
        invalid_reason: "A referenced measure was deleted",
      },
    ]);
    renderWith(<DisabledAggregatesSection projectId="p1" modelId="m1" />);

    const row = (await screen.findByText("agg_unfit")).closest("tr") as HTMLElement;
    expect(within(row).getByText("A referenced measure was deleted")).toBeInTheDocument();
    expect(within(row).getByText(/delete agg_unfit/i)).toBeInTheDocument();
    expect(within(row).getByText(/correct the model/i)).toBeInTheDocument();
    // The section says the model itself stays valid.
    expect(screen.getByRole("alert")).toHaveTextContent(/model itself is valid/i);
    expect(screen.queryByText("agg_off")).not.toBeInTheDocument();
    expect(screen.queryByText("agg_serving")).not.toBeInTheDocument();
  });

  it("shows nothing when no aggregate is disabled for not fitting", async () => {
    listMock.mockResolvedValue([agg("off", "disabled", "healthy")]);
    const { container } = renderWith(
      <DisabledAggregatesSection projectId="p1" modelId="m1" />,
    );
    await waitFor(() => expect(listMock).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});

describe("SharedCalculationsSection", () => {
  beforeEach(() => alertsListMock.mockReset());

  it("asks for the shared-calculation category and lists each fault with its repair text", async () => {
    alertsListMock.mockResolvedValue([
      {
        id: "al1",
        category: "invalid_shared_calculation",
        severity: "warning",
        title: "Composite measure 'units_plus_weight' is invalid",
        detail: "Add the table back to the fact group, or change the composite measure.",
        related_object_type: "measure",
        related_object_id: "m1",
      },
      {
        id: "al2",
        category: "invalid_shared_calculation",
        severity: "warning",
        title: "Shared calculation 'Revenue plus units' is invalid",
        detail: "Add the table back to the fact group, or change the shared calculation.",
        related_object_type: "shared_calculation",
        related_object_id: "r1",
      },
    ]);
    renderWith(<SharedCalculationsSection projectId="p1" modelId="m1" />);

    const composite = (
      await screen.findByText("Composite measure 'units_plus_weight' is invalid")
    ).closest("tr") as HTMLElement;
    expect(within(composite).getByText("composite measure")).toBeInTheDocument();
    expect(within(composite).getByText(/change the composite measure/)).toBeInTheDocument();
    const shared = screen
      .getByText("Shared calculation 'Revenue plus units' is invalid")
      .closest("tr") as HTMLElement;
    expect(within(shared).getByText("shared calculation")).toBeInTheDocument();
    expect(alertsListMock).toHaveBeenCalledWith(
      "p1", "m1", expect.objectContaining({ category: "invalid_shared_calculation" }),
    );
  });

  it("says so when no shared calculation or composite measure fault is reported", async () => {
    alertsListMock.mockResolvedValue([]);
    renderWith(<SharedCalculationsSection projectId="p1" modelId="m1" />);
    expect(
      await screen.findByText(/No shared calculation or composite measure faults were reported/),
    ).toBeInTheDocument();
  });
});
