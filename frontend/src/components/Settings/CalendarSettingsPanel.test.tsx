import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import CalendarSettingsPanel from "./CalendarSettingsPanel";
import { clearSession, dispatchSessionAuthenticated } from "../../api/auth";
import { queryClient as sessionClient } from "../../api/queryClient";

const { getSettings, updateSettings } = vi.hoisted(() => ({
  getSettings: vi.fn(),
  updateSettings: vi.fn(),
}));
vi.mock("../../api/client", () => ({
  calendarSettingsApi: { get: getSettings, update: updateSettings },
}));

describe("CalendarSettingsPanel", () => {
  beforeEach(() => {
    localStorage.setItem("tenant_id", "tenant-a");
    const examples = {
      start_year: "2025", span_short: "2025-26", span_long: "2025-2026",
      span_fy: "FY25-26", end_year: "FY2026",
    };
    const options = { available_formats: Object.keys(examples), format_examples: examples };
    getSettings.mockResolvedValue({ format: "start_year", ...options });
    updateSettings.mockResolvedValue({ format: "span_short", ...options });
  });

  it("saves the format represented by the selected year example", async () => {
    const user = userEvent.setup();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><CalendarSettingsPanel /></QueryClientProvider>);
    const select = await screen.findByLabelText(/fiscal year label format/i);
    await user.click(select);
    await user.click(await screen.findByRole("option", { name: "2025-26" }));
    await user.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(updateSettings).toHaveBeenCalledWith("tenant-a", "span_short"));
    expect(await screen.findByText(/saved/i)).toBeVisible();
  });

  it("keeps the next session's calendar settings after a delayed save", async () => {
    const user = userEvent.setup();
    let finish!: (value: unknown) => void;
    updateSettings.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    const page = () => <QueryClientProvider client={sessionClient}><CalendarSettingsPanel /></QueryClientProvider>;
    const first = render(page());
    await user.click(await screen.findByLabelText(/fiscal year label format/i));
    await user.click(await screen.findByRole("option", { name: "2025-26" }));
    await user.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(finish).toBeDefined());
    const pending = sessionClient.getMutationCache().getAll().at(-1)!;
    act(() => clearSession());
    first.unmount();
    localStorage.setItem("tenant_id", "tenant-a");
    dispatchSessionAuthenticated();
    render(page());
    await screen.findByLabelText(/fiscal year label format/i);
    await act(async () => finish({ format: "span_short", available_formats: ["start_year", "span_short"] }));
    await waitFor(() => expect(pending.state.status).toBe("success"));
    expect(sessionClient.getQueryData(["calendar-settings", "tenant-a"])).toMatchObject({ format: "start_year" });
    cleanup();
    sessionClient.clear();
  });
});
