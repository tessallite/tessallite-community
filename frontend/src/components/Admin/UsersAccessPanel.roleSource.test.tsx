import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfirmProvider } from "../Confirm";
import { I18nContext, loadLocale } from "../../i18n";

// Bug-6642: the admin Users table must surface `role_source` so an operator can
// distinguish an SSO-elevated admin from a manually-promoted one.

const listTenantUsersMock = vi.fn();
const listAssignablePersonasMock = vi.fn().mockResolvedValue([]);

vi.mock("../../api/client", () => ({
  authApi: {
    listTenantUsers: (...args: unknown[]) => listTenantUsersMock(...args),
    listAssignablePersonas: (...args: unknown[]) => listAssignablePersonasMock(...args),
    createTenantUser: vi.fn(),
    updateTenantUser: vi.fn(),
    deleteTenantUser: vi.fn(),
    resetTenantUserPassword: vi.fn(),
  },
  accessApi: {
    list: vi.fn().mockResolvedValue([]),
    preflight: vi.fn().mockResolvedValue({ supersedes: false }),
    grant: vi.fn(),
    revoke: vi.fn(),
  },
  modelsApi: {
    list: vi.fn().mockResolvedValue([]),
  },
}));

import { accessApi, authApi, modelsApi } from "../../api/client";
import UsersAccessPanel from "./UsersAccessPanel";

function renderPanel(qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <UsersAccessPanel projectId="p1" projectName="Project One" />
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

function baseUser(overrides: Record<string, unknown>) {
  return {
    id: "u-0",
    username: "user",
    email: "user@acme.test",
    is_active: true,
    role: "tenant_admin",
    has_completed_onboarding: true,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("UsersAccessPanel role_source badge (Bug-6642)", () => {
  beforeEach(() => {
    listTenantUsersMock.mockReset();
  });

  it("renders an SSO badge for an SSO-provenance user", async () => {
    listTenantUsersMock.mockResolvedValue([
      baseUser({
        id: "u-sso",
        email: "sso-admin@acme.test",
        role_source: "sso",
      }),
    ]);

    renderPanel();

    const cell = await screen.findByText("sso-admin@acme.test");
    const row = cell.closest("tr")!;
    const badge = within(row).getByText("SSO");
    expect(badge).toBeInTheDocument();
    expect(within(row).queryByText("Manual")).not.toBeInTheDocument();

    // The tooltip carries the operator-facing provenance explanation. Guard
    // against the two tooltip keys being swapped by asserting the rendered text.
    await userEvent.hover(badge);
    expect(
      await screen.findByText(/granted automatically from an SSO/i),
    ).toBeInTheDocument();
  });

  it("renders a Manual badge for a manual-provenance user", async () => {
    listTenantUsersMock.mockResolvedValue([
      baseUser({
        id: "u-manual",
        email: "manual-admin@acme.test",
        role_source: "manual",
      }),
    ]);

    renderPanel();

    const cell = await screen.findByText("manual-admin@acme.test");
    const row = cell.closest("tr")!;
    expect(within(row).getByText("Manual")).toBeInTheDocument();
    expect(within(row).queryByText("SSO")).not.toBeInTheDocument();
  });

  it("defaults to Manual when role_source is absent", async () => {
    listTenantUsersMock.mockResolvedValue([
      baseUser({ id: "u-legacy", email: "legacy@acme.test" }),
    ]);

    renderPanel();

    const cell = await screen.findByText("legacy@acme.test");
    const row = cell.closest("tr")!;
    expect(within(row).getByText("Manual")).toBeInTheDocument();
  });

  it("shows the Source column header", async () => {
    listTenantUsersMock.mockResolvedValue([
      baseUser({ id: "u-h", email: "h@acme.test", role_source: "sso" }),
    ]);

    renderPanel();

    await waitFor(() => {
      expect(screen.getByText("Source")).toBeInTheDocument();
    });
  });
});

it("keeps the previous tenant's users out of a new session with a warm cache", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  listTenantUsersMock.mockResolvedValueOnce([baseUser({})]).mockResolvedValueOnce([baseUser({ email: "b@example.test" })]);
  localStorage.setItem("tenant_id", "alpha");
  const first = renderPanel(qc);
  await screen.findByText("user@acme.test");
  first.unmount();
  localStorage.setItem("tenant_id", "beta");
  renderPanel(qc);
  expect(screen.queryByText("user@acme.test")).toBeNull();
  expect(await screen.findByText("b@example.test")).toBeInTheDocument();
  localStorage.removeItem("tenant_id");
});

it("changes active status without reassigning the SSO role and shows validation refusals", async () => {
  listTenantUsersMock.mockResolvedValue([baseUser({ role_source: "sso", role: "analyst" })]);
  vi.mocked(authApi.updateTenantUser).mockRejectedValueOnce({
    response: { data: { detail: [{ msg: "Keep another administrator active" }] } },
  });
  renderPanel();
  const user = userEvent.setup();
  await screen.findByText("Analyst");
  await user.click(await screen.findByRole("button", { name: "Edit user" }));
  await user.click(await screen.findByLabelText("Active"));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("Keep another administrator active")).toBeInTheDocument();
  expect(authApi.updateTenantUser).toHaveBeenCalledWith(expect.any(String), "u-0", { is_active: false });
});

it("names the model grant and explains refused removal", async () => {
  listTenantUsersMock.mockResolvedValue([baseUser({})]);
  vi.mocked(modelsApi.list).mockResolvedValueOnce([{ id: "m", display_name: "Sales" }] as Awaited<ReturnType<typeof modelsApi.list>>);
  vi.mocked(accessApi.list).mockResolvedValueOnce([{
    id: "grant", user_identity: "user@acme.test", model_id: "m", role: "viewer",
  }] as Awaited<ReturnType<typeof accessApi.list>>);
  vi.mocked(accessApi.revoke).mockRejectedValueOnce({ response: { data: { detail: "Last grant" } } });
  vi.mocked(authApi.deleteTenantUser).mockRejectedValueOnce({ response: { data: { detail: "Last administrator" } } });
  renderPanel();
  const user = userEvent.setup();
  await screen.findByText("Model: Sales");
  await user.click(screen.getByRole("button", { name: "Revoke" }));
  const revokeDialog = await screen.findByRole("dialog");
  expect(revokeDialog).toHaveTextContent("Sales");
  await user.click(within(revokeDialog).getByRole("button", { name: "Revoke" }));
  expect(await screen.findByText("Last grant")).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Delete user" }));
  const deleteDialog = within(await screen.findByRole("dialog"));
  await user.type(deleteDialog.getByRole("textbox"), "user@acme.test");
  await user.click(deleteDialog.getByRole("button", { name: "Delete user" }));
  expect(await screen.findByText("Last administrator")).toBeInTheDocument();
});

it("displays translated role labels in French and Portuguese while submitting canonical role codes", async () => {
  const frMessages = await loadLocale("fr");
  const ptMessages = await loadLocale("pt");
  listTenantUsersMock.mockResolvedValue([
    baseUser({ id: "u-admin", email: "admin@acme.test", role: "tenant_admin" }),
    baseUser({ id: "u-tech", email: "tech@acme.test", role: "model_technical" }),
  ]);
  vi.mocked(modelsApi.list).mockResolvedValue([{ id: "m1", display_name: "Sales" }] as Awaited<ReturnType<typeof modelsApi.list>>);
  vi.mocked(accessApi.list).mockResolvedValue([
    { id: "b1", user_identity: "admin@acme.test", model_id: "m1", role: "model_viewer" },
  ] as Awaited<ReturnType<typeof accessApi.list>>);
  vi.mocked(accessApi.grant).mockResolvedValue({} as Awaited<ReturnType<typeof accessApi.grant>>);

  const frQc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const frView = render(
    <I18nContext.Provider value={frMessages}>
      <QueryClientProvider client={frQc}>
        <ConfirmProvider>
          <UsersAccessPanel projectId="p1" projectName="Project One" />
        </ConfirmProvider>
      </QueryClientProvider>
    </I18nContext.Provider>,
  );
  const user = userEvent.setup();
  expect(await screen.findByText("Visionneuse de modèle")).toBeInTheDocument();
  expect(screen.queryByText("model_viewer")).toBeNull();

  await user.click(screen.getByRole("button", { name: frMessages["users.grantAccess"] }));
  const selects = await screen.findAllByRole("combobox");
  await user.click(selects[0]);
  await user.click(within(await screen.findByRole("listbox")).getByRole("option", { name: "tech@acme.test" }));
  await user.click(selects[1]);
  await user.click(within(await screen.findByRole("listbox")).getByRole("option", { name: "Visionneuse de modèle" }));
  await user.click(screen.getByRole("button", { name: frMessages["users.saveButton"] }));
  await waitFor(() =>
    expect(accessApi.grant).toHaveBeenCalledWith("p1", expect.objectContaining({
      user_identity: "tech@acme.test",
      role: "model_viewer",
    })),
  );
  frView.unmount();

  const ptQc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <I18nContext.Provider value={ptMessages}>
      <QueryClientProvider client={ptQc}>
        <ConfirmProvider>
          <UsersAccessPanel projectId="p1" projectName="Project One" />
        </ConfirmProvider>
      </QueryClientProvider>
    </I18nContext.Provider>,
  );
  expect(await screen.findByText("Administrador do Tenant")).toBeInTheDocument();
  expect(screen.getByText("Modelo Técnico")).toBeInTheDocument();
  expect(screen.getByText("Visualizador de Modelos")).toBeInTheDocument();
  expect(screen.queryByText("administrador_do_tenant")).toBeNull();
  expect(screen.queryByText("modelador_técnico")).toBeNull();
  expect(screen.queryByText("visualizador_de_modelos")).toBeNull();
});

it("gives and removes personas for a user (Bug-19447)", async () => {
  listTenantUsersMock.mockResolvedValue([baseUser({ role: "member" })]);
  listAssignablePersonasMock.mockResolvedValue([
    { id: "p-1", name: "Business", model_name: "Sales", project_name: "One", user_ids: ["u-0"] },
    { id: "p-2", name: "Regional", model_name: "Sales", project_name: "One", user_ids: [] },
    { id: "p-3", name: "Regional", model_name: "Stock", project_name: "One", user_ids: [] },
  ]);
  const update = vi.mocked(authApi.updateTenantUser);
  update.mockReset().mockResolvedValue(baseUser({}) as never);
  renderPanel();

  const row = (await screen.findByText("user@acme.test")).closest("tr")!;
  expect(await within(row).findByText("Business (Sales)")).toBeInTheDocument();

  await userEvent.click(within(row).getByRole("button", { name: "Edit user" }));
  const picker = await screen.findByRole("combobox", { name: "Personas" });
  await userEvent.click(picker);
  const stock = (await screen.findByText("One / Stock")).closest("li")!;
  await userEvent.click(within(stock).getByRole("option", { name: "Regional" }));
  await userEvent.click(screen.getByRole("option", { name: "Business" }));
  await userEvent.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(update).toHaveBeenCalledWith(
    expect.anything(), "u-0", { persona_ids: ["p-3"] },
  ));
});
