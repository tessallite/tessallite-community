import { afterEach, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfirmProvider } from "../components/Confirm";
import { schedulerApiClient } from "../api/client";
import SystemAdmin from "./SystemAdmin";

const { list, create, migrate, systemEvents } = vi.hoisted(() => ({
  list: vi.fn(async (_page: { limit: number; offset: number; search?: string }): Promise<unknown[]> => []),
  create: vi.fn(), migrate: vi.fn(), systemEvents: vi.fn(),
}));
vi.mock("../api/client", () => ({
  tenantsApi: { list, create },
  adminApi: { migrateTenant: migrate },
  schedulerApiClient: {
    reseedDemo: vi.fn().mockResolvedValue({ status: "activated" }),
    reseedDemoStatus: vi.fn().mockResolvedValue({ state: "completed" }),
  },
  authApi: {
    listTenantUsers: async () => [{ id: "u", email: "tess@example.test", username: "Tess", role: "member", is_active: true }],
    updateTenantUser: async () => { throw { response: { data: { detail: [{ msg: "Username already taken" }] } } }; },
  },
  systemAuditApi: { list: systemEvents, listActions: async () => [] },
  auditApi: {},
  embedTokensApi: {
    list: async (slug: string) => slug === "alpha"
      ? [{ jti: "token", user_identity: "Alpha reporting", capabilities: ["query"] }]
      : [],
  },
}));
vi.mock("../components/Admin/SystemLogsPanel", () => ({ default: () => null }));
vi.mock("../components/HelpIconButton", () => ({ default: () => null }));
vi.mock("../components/Settings/EffectiveAccessPreview", () => ({ default: () => null }));

afterEach(() => {
  localStorage.clear();
  list.mockReset();
});

function renderPage() {
  localStorage.setItem("user_role", "system_admin");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmProvider><SystemAdmin /></ConfirmProvider>
    </QueryClientProvider>,
  );
}

it("recovers a committed tenant without creating it twice and opens the platform audit", async () => {
  const tenant = { id: "id", slug: "alpha", display_name: "Alpha", is_active: true };
  list.mockResolvedValueOnce([]).mockResolvedValue([tenant]);
  create.mockResolvedValue(tenant);
  migrate.mockRejectedValueOnce(new Error("unavailable")).mockResolvedValue({ status: "ok" });
  systemEvents.mockResolvedValue({ total: 1, items: [{
    id: "event", action: "tenant.create", severity: "info", tenant_slug: "alpha",
    timestamp: new Date().toISOString(),
  }] });
  const user = userEvent.setup();
  renderPage();
  await user.click(screen.getByRole("button", { name: "Add Tenant" }));
  await user.type(await screen.findByLabelText("Slug"), "alpha");
  await user.type(screen.getByLabelText("Display name"), "Alpha");
  await user.click(screen.getByRole("button", { name: "Create" }));
  expect(await screen.findByText(/Migration failed for alpha/)).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Run migrations" }));
  expect(await screen.findByText("Migrations completed for alpha.")).toBeInTheDocument();
  expect(create).toHaveBeenCalledOnce();
  expect(migrate.mock.calls).toEqual([["alpha"], ["alpha"]]);
  await user.click(screen.getByRole("button", { name: "System audit log" }));
  expect(await screen.findByText("tenant.create")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Close" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  await user.click(await screen.findByText("Alpha"));
  await user.click(await screen.findByRole("checkbox"));
  expect(await screen.findByText("Username already taken")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Add User" }));
  expect(await screen.findByLabelText("Username")).toHaveValue("");
});

it("shows rejected edits and opens the selected tenant's read-only inventory", async () => {
  list.mockResolvedValue([{ id: "one", slug: "alpha", display_name: "Alpha team", is_active: true }]);
  const user = userEvent.setup();
  renderPage();
  await user.click(await screen.findByText("Alpha team"));
  await user.click(await screen.findByRole("button", { name: "Edit user" }));
  await user.type(await screen.findByDisplayValue("Tess"), "a");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("Username already taken")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(await screen.findByRole("button", { name: "Embed tokens" }));
  const inventory = within(await screen.findByRole("dialog", { name: "Alpha team" }));
  expect(await inventory.findByText("Alpha reporting")).toBeInTheDocument();
  expect(inventory.queryByRole("button", { name: "Revoke" })).toBeNull();
});

it("explains a refused reset and retries unavailable status without restarting the reset", async () => {
  vi.mocked(schedulerApiClient.reseedDemo).mockRejectedValueOnce({
    response: { status: 409, data: { detail: "Scheduler is paused" } },
  });
  vi.mocked(schedulerApiClient.reseedDemoStatus).mockResolvedValueOnce({ state: "idle" } as never)
    .mockRejectedValueOnce(new Error("Network Error"));
  localStorage.setItem("user_role", "system_admin");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmProvider><SystemAdmin /></ConfirmProvider>
    </QueryClientProvider>,
  );
  const reset = screen.getByRole("button", { name: "Reset demo tenant" });
  await waitFor(() => expect(reset).toBeEnabled());
  await userEvent.click(reset);
  await userEvent.click(screen.getByRole("button", { name: "Reset demo" }));
  expect(await screen.findByText("Scheduler is paused")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Reset demo" }));
  expect(await screen.findByText(/Reset status is unavailable/)).toBeVisible();
  expect(await screen.findByRole("button", { name: "Reset demo tenant" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Check status again" }));
  expect(schedulerApiClient.reseedDemo).toHaveBeenCalledTimes(2);
  expect(await screen.findByText("Demo tenant reseeded.")).toBeVisible();
});

it.each([
  ["queued", async () => ({ state: "queued" }), /Reseeding the demo tenant/],
  ["running", async () => ({ state: "running" }), /Reseeding the demo tenant/],
  ["unknown", async () => { throw new Error("Network Error"); }, /Reset status is unavailable/],
])("keeps the reset unavailable on return while its state is %s", async (_state, read, message) => {
  const status = vi.mocked(schedulerApiClient.reseedDemoStatus);
  status.mockImplementationOnce(read as never);
  localStorage.setItem("user_role", "system_admin");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmProvider><SystemAdmin /></ConfirmProvider>
    </QueryClientProvider>,
  );
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.getByRole("button", { name: "Reset demo tenant" })).toBeDisabled();
});

it("denies a tenant administrator direct access to the demo reset", () => {
  localStorage.setItem("user_role", "tenant_admin");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmProvider><SystemAdmin /></ConfirmProvider>
    </QueryClientProvider>,
  );
  expect(screen.getByRole("alert")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Reset demo tenant" })).toBeNull();
});

it("reaches and administers a tenant beyond the first page, by paging and by search", async () => {
  // "zulu" sorts after the first page of 100.
  const rows = [
    { id: "one", slug: "alpha", display_name: "Alpha team", is_active: true },
    ...Array.from({ length: 99 }, (_, i) => {
      const slug = `t${String(i).padStart(3, "0")}`;
      return { id: slug, slug, display_name: `Tenant ${slug}`, is_active: true };
    }),
    { id: "last", slug: "zulu", display_name: "Zulu team", is_active: true },
  ];
  // A stand-in for the bounded tenant endpoint: slug order, limit/offset pages
  // and a search over the whole collection.
  list.mockImplementation(async ({ limit, offset, search }) => {
    const q = (search ?? "").toLowerCase();
    return rows
      .filter((t) => !q || t.slug.includes(q) || t.display_name.toLowerCase().includes(q))
      .slice(offset, offset + limit);
  });
  const user = userEvent.setup();
  renderPage();
  await screen.findByText("Alpha team");
  expect(screen.queryByText("Zulu team")).toBeNull();
  const loadMore = screen.getByText("Load more tenants");
  expect(loadMore).toHaveRole("button");
  expect(loadMore).toHaveAccessibleName("Load more tenants");
  await user.click(loadMore);
  expect(await screen.findByText("Zulu team")).toBeInTheDocument();
  expect(screen.getByText("All tenants are shown.")).toBeInTheDocument();

  const search = screen.getByPlaceholderText("Search tenants");
  fireEvent.change(search, { target: { value: "zulu" } });
  await user.click(await screen.findByText("Zulu team"));
  expect(screen.queryByText("Alpha team")).toBeNull();
  expect(screen.getByText("All matching tenants are shown.")).toBeInTheDocument();

  // The selection survives a search that no longer lists the tenant.
  fireEvent.change(search, { target: { value: "alpha" } });
  await screen.findByText("Alpha team");
  expect(screen.queryByText("Zulu team")).toBeNull();
  expect(screen.getByText(/Users\s+— Zulu team/)).toBeInTheDocument();
  expect(await screen.findByText("tess@example.test - Member")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Embed tokens" })).toBeInTheDocument();
});
