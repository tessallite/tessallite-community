import { useBuilderStore } from "../../store/builderStore";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import userEvent from "@testing-library/user-event";

const getAggregateLifecycleMock = vi.fn();

vi.mock("../../api/client", () => ({
  optimizerApiClient: {
    getAggregateLifecycle: (...args: unknown[]) =>
      getAggregateLifecycleMock(...args),
  },
}));

import LifecycleLogPanel from "./LifecycleLogPanel";

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/m/model-1"]}>
        <Routes>
          <Route path="/m/:modelId" element={<LifecycleLogPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("LifecycleLogPanel", () => {
  beforeEach(() => {
    useBuilderStore.getState().setReadOnly(false);
    getAggregateLifecycleMock.mockReset();
  });

  it("explains unavailable diagnostics without requesting protected data", async () => {
    useBuilderStore.getState().setReadOnly(true);
    renderPanel();
    expect(await screen.findByText("Optimizer diagnostics require model authoring access.")).toBeInTheDocument();
    expect(getAggregateLifecycleMock).not.toHaveBeenCalled();
    useBuilderStore.getState().setReadOnly(false);
  });

  it("shows the empty-state when there are no events", async () => {
    getAggregateLifecycleMock.mockResolvedValue({
      model_id: "model-1",
      events: [],
    });

    renderPanel();

    await waitFor(() => {
      expect(
        screen.getByText(/no lifecycle events yet/i),
      ).toBeInTheDocument();
    });
  });

  it("renders rows for created and validated events", async () => {
    getAggregateLifecycleMock.mockResolvedValue({
      model_id: "model-1",
      events: [
        {
          id: "ev-1",
          aggregate_id: "11111111-1111-1111-1111-111111111111",
          event_type: "validated",
          reason: "feedback_sweep",
          payload: { hit_count: 5 },
          occurred_at: "2026-04-25T12:00:00Z",
        },
        {
          id: "ev-2",
          aggregate_id: "22222222-2222-2222-2222-222222222222",
          event_type: "created",
          reason: "predictive",
          payload: {},
          occurred_at: "2026-04-24T12:00:00Z",
        },
      ],
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByText("validated")).toBeInTheDocument();
    });
    expect(screen.getByText("created")).toBeInTheDocument();
    expect(screen.getByText("feedback_sweep")).toBeInTheDocument();
  });

  it("filters recorded event types and identifies imported aggregates by name", async () => {
    const event = {
      id: "event", aggregate_id: "agg-1", aggregate_name: "agg_imported", event_type: "pending_on_import",
      reason: null, payload: {}, occurred_at: "2026-04-25T12:00:00Z",
    };
    getAggregateLifecycleMock.mockResolvedValue({
      model_id: "model-1", events: [event], event_types: ["pending_on_import"],
    });
    renderPanel();
    expect(await screen.findByText("agg_imported")).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole("combobox", { name: "Event type" }));
    expect(screen.queryByRole("option", { name: "refresh failed" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: "Pending rebuild after import" }));
    await waitFor(() => expect(getAggregateLifecycleMock).toHaveBeenCalledWith(
      "model-1", { eventType: "pending_on_import" },
    ));
  });

  it("labels reused aggregate intent without presenting it as a build prediction", async () => {
    getAggregateLifecycleMock.mockResolvedValue({
      model_id: "model-1",
      events: [
        {
          id: "ev-intent",
          aggregate_id: "33333333-3333-3333-3333-333333333333",
          event_type: "value_predicted",
          reason: null,
          payload: {
            intent_only: true,
            replaces: ["old-aggregate"],
            replacement_workloads: ["query-fingerprint:persona-id"],
            baseline_ms: {},
            predicted_ms_per_day: 0,
          },
          occurred_at: "2026-04-26T12:00:00Z",
        },
        {
          id: "ev-build",
          aggregate_id: "44444444-4444-4444-4444-444444444444",
          event_type: "value_predicted",
          reason: null,
          payload: { baseline_ms: { fp: 100 }, predicted_ms_per_day: 50 },
          occurred_at: "2026-04-25T12:00:00Z",
          saving: {
            kind: "estimated", ms_per_day: -1500,
            baseline_at: "2026-04-25T12:00:00Z", baseline_queries: 3,
          },
        },
        {
          id: "ev-retired",
          aggregate_id: "55555555-5555-5555-5555-555555555555",
          event_type: "retired_idle",
          reason: "no use",
          payload: {},
          occurred_at: "2026-04-24T12:00:00Z",
          saving: { kind: "measured", ms_per_day: -2000 },
        },
        {
          id: "ev-retired-unmeasured",
          aggregate_id: "66666666-6666-6666-6666-666666666666",
          event_type: "retired",
          reason: "cap",
          payload: { measured_saving_ms_per_day: null },
          occurred_at: "2026-04-23T12:00:00Z",
          saving: { kind: "unavailable", ms_per_day: null },
        },
      ],
    });

    renderPanel();

    await waitFor(() => {
      expect(
        screen.getByText("replacement intent (no build prediction)"),
      ).toBeInTheDocument();
    });
    expect(screen.getByText('replaces=["old-aggregate"]')).toBeInTheDocument();
    expect(screen.getByText("saving predicted")).toBeInTheDocument();
    const intentRow = screen.getByText("replacement intent (no build prediction)").closest("tr");
    expect(intentRow).not.toBeNull();
    expect(within(intentRow!).queryByText(/replacement_workloads|predicted_ms_per_day/)).toBeNull();
    // Constitution 4.22: labelled, net of refresh time, negative shown.
    expect(screen.getByText(/^Estimated saving: -1\.5 s per day after refresh time, against the time 3 queries took before the build/)).toBeInTheDocument();
    expect(screen.getByText("Measured saving: -2.0 s per day after refresh time")).toBeInTheDocument();
    // A retirement with no source baseline to compare says so instead of showing 0.
    expect(screen.getByText(/^Saving not measured: none of its queries ran from the source/)).toBeInTheDocument();
    expect(within(intentRow!).queryByText(/saving:/)).toBeNull();
  });

  it("writes one baseline query in the singular and groups large savings", async () => {
    getAggregateLifecycleMock.mockResolvedValue({
      model_id: "model-1",
      events: [
        {
          id: "ev-build",
          aggregate_id: "44444444-4444-4444-4444-444444444444",
          event_type: "value_predicted",
          reason: null,
          payload: { baseline_ms: { fp: 100 }, predicted_ms_per_day: 50 },
          occurred_at: "2026-04-25T12:00:00Z",
          saving: {
            kind: "estimated", ms_per_day: 1234567,
            baseline_at: "2026-04-25T12:00:00Z", baseline_queries: 1,
          },
        },
      ],
    });

    renderPanel();

    expect(await screen.findByText(
      /^Estimated saving: 1,234\.6 s per day after refresh time, against the time 1 query took before the build/,
    )).toBeInTheDocument();
  });
});
