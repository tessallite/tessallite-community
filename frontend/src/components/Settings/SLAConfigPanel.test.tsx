import { beforeEach, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { schedulerApiClient } from "../../api/client";
import { SLAConfigPanel } from "./SLAConfigPanel";

vi.mock("../../api/client", () => ({
  schedulerApiClient: { getSLA: vi.fn(), deleteSLA: vi.fn() },
}));
vi.mock("../Confirm", () => ({ useConfirm: () => async () => true }));

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <SLAConfigPanel projectId="project" modelId="model" />
    </QueryClientProvider>,
  );
}

beforeEach(() => { vi.resetAllMocks(); });

it("allows configuration only after a missing SLA response", async () => {
  vi.mocked(schedulerApiClient.getSLA)
    .mockRejectedValueOnce({ isAxiosError: true, response: { status: 403, data: { detail: "Access refused" } } })
    .mockRejectedValueOnce({ isAxiosError: true, response: { status: 404 } });
  renderPanel();

  expect(await screen.findByRole("alert")).toHaveTextContent("Access refused");
  expect(screen.queryByRole("button", { name: "Configure SLA" })).not.toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "Configure SLA" })).toBeEnabled();
});

it("keeps an existing SLA visible when removal fails", async () => {
  vi.mocked(schedulerApiClient.getSLA).mockResolvedValue({
    target_completion_time: "07:00",
    grace_period_minutes: 15,
    max_retries: 1,
    alert_on_breach: true,
  } as Awaited<ReturnType<typeof schedulerApiClient.getSLA>>);
  vi.mocked(schedulerApiClient.deleteSLA).mockRejectedValue({
    response: { data: { detail: "The SLA could not be removed" } },
  });
  renderPanel();
  await userEvent.setup().click(await screen.findByRole("button", { name: "Remove" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("The SLA could not be removed");
  await waitFor(() => expect(screen.getByRole("button", { name: "Remove" })).toBeEnabled());
  expect(screen.getByText(/07:00 UTC/)).toBeInTheDocument();
});
