import { beforeEach, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { AggregateDefinition } from "../../api/types";
import { aggregatesApi, schedulerApiClient } from "../../api/client";
import AggregateDrawer from "./AggregateDrawer";

vi.mock("../../api/client", () => ({
  aggregatesApi: { update: vi.fn(), create: vi.fn(), setPolicy: vi.fn() },
  schedulerApiClient: { triggerRefresh: vi.fn() },
}));
vi.mock("../../api/hooks", () => {
  const measures = [{ id: "amount", name: "amount", default_agg: "sum", is_additive: true }];
  const targets = [{ id: "target", display_name: "Summary target" }];
  return {
    useDimensions: () => ({ data: undefined }),
    useMeasures: () => ({ data: measures }),
    useTargets: () => ({ data: targets }),
  };
});
vi.mock("../AggregateEstimate", () => ({ default: () => null }));
vi.mock("../Confirm", () => ({ useConfirm: () => async () => true }));
vi.mock("../../store/useModelEditorStore", () => ({ useModelNeedsSaveOrDeploy: () => false }));

function renderDrawer(aggregate: Partial<AggregateDefinition>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onClose = vi.fn();
  render(
    <QueryClientProvider client={client}>
      <AggregateDrawer
        open
        mode="edit"
        projectId="project"
        modelId="model"
        aggregate={{ id: "aggregate", status: "fresh", physical_table_name: "agg_sales", ...aggregate } as AggregateDefinition}
        onClose={onClose}
      />
    </QueryClientProvider>,
  );
  return onClose;
}

beforeEach(() => { vi.clearAllMocks(); });

it("disables serving without retiring the aggregate", async () => {
  const onClose = renderDrawer({});
  const user = userEvent.setup();

  await user.click(await screen.findByRole("combobox", { name: "Status" }));
  await user.click(screen.getByRole("option", { name: "Disabled" }));
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(aggregatesApi.update).toHaveBeenCalledExactlyOnceWith("project", "model", "aggregate", {
    status: "disabled",
  });
});

it("shows stale serving state and a failed rebuild result", async () => {
  vi.mocked(schedulerApiClient.triggerRefresh).mockResolvedValue({
    run_id: "run",
    aggregate_id: "aggregate",
    status: "failed",
    refresh_mode: "full",
    error_message: "The source connection was unavailable",
  });
  renderDrawer({ is_stale: true });
  expect(await screen.findByRole("combobox", { name: "Status" })).toHaveTextContent("Stale");
  await userEvent.setup().click(screen.getByRole("button", { name: "Rebuild now" }));
  expect(await screen.findByText("The source connection was unavailable")).toBeInTheDocument();
});

it("shows the system reason for disabling an aggregate", async () => {
  renderDrawer({ status: "disabled", invalid_reason: "The model no longer has a matching dimension" });
  expect(await screen.findByText(/no longer fits the model: The model no longer has a matching dimension/)).toBeInTheDocument();
});

it("saves option edits without changing a product disable", async () => {
  const onClose = renderDrawer({
    status: "disabled",
    invalid_reason: "A referenced measure was deleted",
    include_quantiles: false,
    include_stats: false,
    is_stale: true,
  });
  vi.mocked(aggregatesApi.update).mockResolvedValue({ id: "aggregate" } as AggregateDefinition);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("checkbox", { name: /include dispersion-stat columns/i }));
  await user.click(screen.getByRole("button", { name: /^save$/i }));

  await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  expect(aggregatesApi.update).toHaveBeenCalledExactlyOnceWith(
    "project", "model", "aggregate", { include_stats: true },
  );
});

it.each([false, true])("uses one create transaction after any grain confirmation (%s)", async (confirmGrain) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onClose = vi.fn();
  if (confirmGrain) {
    vi.mocked(aggregatesApi.create).mockRejectedValueOnce({
      response: { data: { detail: { error: "redundant_grain", redundant: [
        { grain: "country", partner_column: "country_code", reason: "Same grain" },
      ] } } },
    });
  }
  vi.mocked(aggregatesApi.create).mockResolvedValue({ id: "aggregate" } as AggregateDefinition);
  render(
    <QueryClientProvider client={qc}>
      <AggregateDrawer open mode="create" projectId="project" modelId="model"
        initialGrain={["country"]} onClose={onClose} />
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  await user.click(screen.getByRole("combobox", { name: "Measures" }));
  await user.click(screen.getByRole("option", { name: "amount (sum)" }));
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "Save" }));
  if (confirmGrain) {
    await user.click(await screen.findByRole("button", { name: "Create anyway" }));
  }
  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(aggregatesApi.create).toHaveBeenLastCalledWith("project", "model", expect.objectContaining({
    target_id: "target", grain: ["country"], measure_names: ["amount"],
    ...(confirmGrain && { confirm_redundant_grain: true }),
  }));
  expect(aggregatesApi.create).toHaveBeenCalledTimes(confirmGrain ? 2 : 1);
  expect(aggregatesApi.setPolicy).not.toHaveBeenCalled();
});
