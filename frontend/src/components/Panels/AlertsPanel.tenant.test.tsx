import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { ConfirmProvider } from "../Confirm";
import AlertsPanel from "./AlertsPanel";

const tenantList = vi.fn();
const tenantEventTypes = vi.fn();
const tenantCreate = vi.fn();
const tenantDeliveries = vi.fn();

vi.mock("../../api/client", () => ({
  notificationsApi: {
    tenantList: (...args: unknown[]) => tenantList(...args),
    tenantEventTypes: (...args: unknown[]) => tenantEventTypes(...args),
    tenantCreate: (...args: unknown[]) => tenantCreate(...args),
    tenantDeliveries: (...args: unknown[]) => tenantDeliveries(...args),
    tenantUpdate: vi.fn(), tenantRemove: vi.fn(), tenantTestRoute: vi.fn(),
    list: vi.fn(), eventTypes: vi.fn(), deliveries: vi.fn(),
  },
}));

vi.mock("../HelpIconButton", () => ({ default: () => null }));

describe("tenant notification routes", () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it("reports a delivery read failure and requires confirmation before route deletion", async () => {
    const { notificationsApi } = await import("../../api/client");
    tenantList.mockResolvedValue([{ id: "r1", channel_type: "in_app", event_type: "core_restarted", enabled: true }]);
    tenantEventTypes.mockResolvedValue([]);
    tenantDeliveries.mockRejectedValueOnce(new Error("offline"));
    vi.mocked(notificationsApi.tenantRemove).mockRejectedValueOnce(new Error("denied"));
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter><ConfirmProvider><AlertsPanel scope="tenant" /></ConfirmProvider></MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Failed to load alerts.")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: /test alert/i }));
    await waitFor(() => expect(notificationsApi.tenantTestRoute).toHaveBeenCalledWith("r1"));
    await userEvent.click(await screen.findByRole("button", { name: /delete route/i }));
    expect(notificationsApi.tenantRemove).not.toHaveBeenCalled();
    await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
    expect(await screen.findByText("Could not delete the alert route.")).toBeInTheDocument();
  });

  it("loads the tenant scope and creates a Core restart route", async () => {
    tenantList.mockResolvedValue([]);
    tenantEventTypes.mockResolvedValue([{ value: "core_restarted", label: "Core Restarted" }]);
    tenantCreate.mockResolvedValue({ id: "route-1" });
    tenantDeliveries.mockResolvedValue([]);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <I18nContext.Provider value={en as Record<string, string>}>
          <MemoryRouter><ConfirmProvider><AlertsPanel scope="tenant" /></ConfirmProvider></MemoryRouter>
        </I18nContext.Provider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(tenantList).toHaveBeenCalledOnce());
    expect(tenantEventTypes).toHaveBeenCalledOnce();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add route" }));
    await user.click(screen.getByRole("combobox", { name: "Event type" }));
    await user.click(screen.getByRole("option", { name: "Core Restarted" }));
    await user.type(screen.getByLabelText(/Recipients/i), "admin@example.com");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(tenantCreate).toHaveBeenCalledWith({
      event_type: "core_restarted", channel_type: "email",
      channel_config: { recipients: ["admin@example.com"] }, enabled: true,
    }));
  });
});

describe("tenant in-app alerts (Bug-10446)", () => {
  it("lists a Core restarted in-app alert and creates an in-app route", async () => {
    tenantList.mockResolvedValue([]);
    tenantEventTypes.mockResolvedValue([{ value: "core_restarted", label: "Core Restarted" }]);
    tenantCreate.mockResolvedValue({ id: "route-2" });
    tenantDeliveries.mockResolvedValue([{
      id: "d-1", event_type: "core_restarted", channel_type: "in_app",
      target: "in-app", status: "sent", subject: "Core restarted",
      message: "Core restarted on host core-1", created_at: "2026-09-28T10:00:00Z",
    }]);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <I18nContext.Provider value={en as Record<string, string>}>
          <MemoryRouter><ConfirmProvider><AlertsPanel scope="tenant" /></ConfirmProvider></MemoryRouter>
        </I18nContext.Provider>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Core restarted")).toBeInTheDocument();
    expect(await screen.findByText("Core Restarted")).toBeInTheDocument();
    expect(screen.getByText(new Date("2026-09-28T10:00:00Z").toLocaleString())).toBeInTheDocument();
    expect(screen.getByText("Core restarted on host core-1")).toBeInTheDocument();
    expect(screen.getByText("Recent alerts and deliveries")).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add route" }));
    await user.click(screen.getByRole("combobox", { name: "Event type" }));
    await user.click(screen.getByRole("option", { name: "Core Restarted" }));
    await user.click(screen.getByRole("combobox", { name: "Channel" }));
    expect(screen.queryByRole("option", { name: "Slack" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: "In-app" }));
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(tenantCreate).toHaveBeenCalledWith({
      event_type: "core_restarted", channel_type: "in_app",
      channel_config: {}, enabled: true,
    }));
  });
});
