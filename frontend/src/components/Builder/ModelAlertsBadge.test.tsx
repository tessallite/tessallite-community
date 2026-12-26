import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useBuilderStore } from "../../store/builderStore";

const countMock = vi.fn();
vi.mock("../../api/client", () => ({
  alertsApi: { count: (...args: unknown[]) => countMock(...args) },
}));
vi.mock("../../i18n", () => ({
  useT: () => (key: string, vars?: Record<string, string>) => `${key}:${vars?.count ?? ""}`,
}));

import ModelAlertsBadge from "./ModelAlertsBadge";

function renderBadge() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ModelAlertsBadge projectId="p1" modelId="m1" />
    </QueryClientProvider>,
  );
}

describe("ModelAlertsBadge", () => {
  beforeEach(() => {
    countMock.mockReset();
    act(() => useBuilderStore.getState().reset());
  });

  it("shows the model's open alert count from the server", async () => {
    countMock.mockResolvedValue({ total: 3, filtered_total: 3 });
    renderBadge();
    expect(await screen.findByText("3")).toBeTruthy();
    expect(countMock).toHaveBeenCalledWith("p1", "m1");
  });

  it("opens Model Health when clicked", async () => {
    countMock.mockResolvedValue({ total: 1, filtered_total: 1 });
    renderBadge();
    await screen.findByText("1");
    await userEvent.click(screen.getByTestId("btn-model-alerts"));
    expect(useBuilderStore.getState().miniTab).toBe("matrix");
  });
});
