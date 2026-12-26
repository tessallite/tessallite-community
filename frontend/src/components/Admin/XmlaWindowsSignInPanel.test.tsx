import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Bug-10554: tenant switches for Power BI's Windows sign-in on XMLA.

const getMock = vi.fn();
const updateMock = vi.fn();

vi.mock("../../api/client", () => ({
  xmlaWindowsAuthApi: {
    get: (tenantId: string) => getMock(tenantId),
    update: (tenantId: string, body: unknown) => updateMock(tenantId, body),
  },
}));

import XmlaWindowsSignInPanel from "./XmlaWindowsSignInPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <XmlaWindowsSignInPanel />
    </QueryClientProvider>,
  );
}

describe("XmlaWindowsSignInPanel", () => {
  beforeEach(() => {
    localStorage.setItem("tenant_id", "acme");
    getMock.mockReset().mockResolvedValue({
      delegating_accounts: ["svc-pbigw@CORP.EXAMPLE"],
      ntlm_token_fallback: false,
      ntlm_password_sign_in: true,
      deployment_enabled: true,
    });
    updateMock.mockReset().mockImplementation((_t, body) => Promise.resolve(body));
  });
  afterEach(() => localStorage.removeItem("tenant_id"));

  it("shows the workspace's stored settings", async () => {
    renderPanel();
    const field = await screen.findByDisplayValue("svc-pbigw@CORP.EXAMPLE");
    expect(field).toBeTruthy();
    expect(getMock).toHaveBeenCalledWith("acme");
    const [tokens, passwords] = screen.getAllByRole("checkbox") as HTMLInputElement[];
    expect(tokens.checked).toBe(false);
    expect(passwords.checked).toBe(true);
    expect(screen.getByText("XMLA Windows sign-in is on for this deployment.")).toBeInTheDocument();
  });

  it("warns when the deployment switch is off even if workspace sign-in is enabled", async () => {
    getMock.mockResolvedValue({
      delegating_accounts: [], ntlm_token_fallback: true,
      ntlm_password_sign_in: true, deployment_enabled: false,
    });
    renderPanel();
    expect(await screen.findByText(/XMLA Windows sign-in is off for this deployment/)).toBeInTheDocument();
    expect(screen.getAllByRole("checkbox").every((control) => (control as HTMLInputElement).checked)).toBe(true);
  });

  it("saves the accounts as a list and the NTLM switch", async () => {
    renderPanel();
    const field = await screen.findByDisplayValue("svc-pbigw@CORP.EXAMPLE");
    fireEvent.change(field, { target: { value: "svc-a@CORP.EXAMPLE, , svc-b@CORP.EXAMPLE" } });
    const [tokens, passwords] = screen.getAllByRole("checkbox");
    fireEvent.click(tokens);
    fireEvent.click(passwords);
    fireEvent.click(screen.getByRole("button", { name: /save windows sign-in settings/i }));
    await waitFor(() =>
      expect(updateMock).toHaveBeenCalledWith("acme", {
        delegating_accounts: ["svc-a@CORP.EXAMPLE", "svc-b@CORP.EXAMPLE"],
        ntlm_token_fallback: true,
        ntlm_password_sign_in: false,
      }),
    );
    expect(await screen.findByText(/windows sign-in settings saved/i)).toBeTruthy();
  });

  it("renders nothing without a workspace", () => {
    localStorage.removeItem("tenant_id");
    const { container } = renderPanel();
    expect(container.textContent).toBe("");
    expect(getMock).not.toHaveBeenCalled();
  });

  it("keeps unloaded settings disabled until the saved values arrive", async () => {
    // G28R-08: an early edit must not overwrite saved switches with defaults.
    let resolveSettings!: (value: unknown) => void;
    getMock.mockReturnValue(new Promise((resolve) => { resolveSettings = resolve; }));
    renderPanel();
    expect(screen.getByRole("textbox")).toBeDisabled();
    for (const control of screen.getAllByRole("checkbox")) expect(control).toBeDisabled();
    expect(screen.getByRole("button", { name: /save windows sign-in settings/i })).toBeDisabled();
    expect(updateMock).not.toHaveBeenCalled();
    resolveSettings({
      delegating_accounts: ["saved@CORP.EXAMPLE"],
      ntlm_token_fallback: true,
      ntlm_password_sign_in: true,
    });
    expect(await screen.findByDisplayValue("saved@CORP.EXAMPLE")).toBeEnabled();
    for (const control of screen.getAllByRole("checkbox")) expect(control).toBeChecked();
  });

  it("does not offer edits after the initial settings read fails", async () => {
    // G28R-08: a failed read must not become an editable empty configuration.
    getMock.mockRejectedValue(new Error("unavailable"));
    renderPanel();
    await screen.findByText(/could not load windows sign-in settings/i);
    expect(screen.getByRole("textbox")).toBeDisabled();
    for (const control of screen.getAllByRole("checkbox")) expect(control).toBeDisabled();
    expect(updateMock).not.toHaveBeenCalled();
  });

  it("shows a rejected Windows principal and describes both sign-in switches", async () => {
    updateMock.mockRejectedValue({ response: { data: { detail: [{ msg: "guest is not a Windows principal (user@REALM)" }] } } });
    renderPanel();
    const field = await screen.findByDisplayValue("svc-pbigw@CORP.EXAMPLE");
    fireEvent.change(field, { target: { value: "guest" } });
    const [tokens, passwords] = screen.getAllByRole("checkbox");
    expect(tokens).toHaveAttribute("aria-describedby", "xmla-ntlm-help");
    expect(passwords).toHaveAttribute("aria-describedby", "xmla-ntlm-password-help");
    fireEvent.click(screen.getByRole("button", { name: /save windows sign-in settings/i }));
    expect(await screen.findByText(/guest is not a Windows principal/)).toBeInTheDocument();
  });
});
