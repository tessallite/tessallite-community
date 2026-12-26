// Bug-9324: the revoke-failure alert must use its own i18n key — never the
// load-failed string, never raw English.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { embedTokensApi } from "../../api/client";
import { ConfirmProvider } from "../Confirm";
import EmbedTokensPanel from "./EmbedTokensPanel";

vi.mock("../../api/client", () => ({
  projectsApi: { list: async () => [{ id: "project", display_name: "Operations" }] },
  modelsApi: { list: async () => [] },
  embedTokensApi: {
    mint: vi.fn(),
    list: vi.fn(),
    revoke: vi.fn(),
  },
}));

const TOKEN = {
  jti: "jti-1",
  user_identity: "analyst@example.com",
  expires_at: null,
  revoked_at: null,
};

function renderPanel(messages: Record<string, string>) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
        <ConfirmProvider><EmbedTokensPanel /></ConfirmProvider>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  return qc;
}

describe("EmbedTokensPanel revoke-failure copy (Bug-9324)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (embedTokensApi.list as ReturnType<typeof vi.fn>).mockResolvedValue([TOKEN]);
  });

  it("shows the dedicated revoke-failure message when revoke errors", async () => {
    (embedTokensApi.revoke as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error("boom"),
    );
    renderPanel(en as Record<string, string>);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(embedTokensApi.revoke).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("button", { name: "Revoke" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Revoke" }));
    await waitFor(() =>
      expect(
        screen.getByText("Could not revoke the embed token."),
      ).toBeInTheDocument(),
    );
    // The load-failed copy must NOT be reused for a revoke failure.
    expect(
      screen.queryByText("Could not load embed tokens."),
    ).not.toBeInTheDocument();
  });

  it("still uses the load-failed key for a list failure", async () => {
    (embedTokensApi.list as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error("boom"),
    );
    renderPanel(en as Record<string, string>);
    expect(
      await screen.findByText("Could not load embed tokens."),
    ).toBeInTheDocument();
  });

  it("renders revoke-failure copy through the translator, never raw English", async () => {
    const marked: Record<string, string> = {};
    for (const key of Object.keys(en as Record<string, string>)) {
      marked[key] = `‹${key}›`;
    }
    (embedTokensApi.revoke as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error("boom"),
    );
    renderPanel(marked);
    const user = userEvent.setup();
    await user.click(
      await screen.findByRole("button", { name: "‹embedTokens.revoke›" }),
    );
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "‹embedTokens.revoke›" }));
    expect(
      await screen.findByText("‹embedTokens.revokeFailed›"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Could not revoke the embed token.")).toBeNull();
  });
});

it("identifies expired grants and prevents revocation", async () => {
  vi.mocked(embedTokensApi.list).mockResolvedValueOnce([{
    ...TOKEN, actor_email: "admin@example.test", capabilities: ["explore"],
    project_ids: ["p"], project_names: ["Finance"], persona_id: "a", persona_name: "Managers",
    expires_at: new Date(Date.now() - 1000).toISOString(),
  }]);
  renderPanel(en);
  expect(await screen.findByText("Expired")).toBeInTheDocument();
  expect(screen.getByText(/Finance.*Managers/)).toBeInTheDocument();
  expect(screen.getByText("admin@example.test")).toBeInTheDocument();
  expect(screen.getByText("explore")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Revoke" })).toBeDisabled();
});

it("issues only the selected scope and drops the one-time value when closed", async () => {
  localStorage.setItem("tenant_id", "acme");
  const user = userEvent.setup();
  vi.mocked(embedTokensApi.list).mockResolvedValueOnce([]).mockRejectedValue(new Error("Refresh failed"));
  const mappingIdentity = "embed:4c0b506271de13991a5c4cb7e88dfe231efcc54e401b063678f8151a8a2e480d";
  vi.mocked(embedTokensApi.mint).mockResolvedValue({
    token: "shown-once",
    expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
    scope: {
      tenant_id: "acme", user_identity: "Analyst", mapping_identity: mappingIdentity,
      project_ids: ["project"], model_ids: null, persona_id: null, project_persona_id: null,
      capabilities: ["query"], expiry_minutes: 15, rls: { role: "North", groups: null, claims: null },
    },
  });
  const qc = renderPanel(en);
  await user.click(await screen.findByRole("button", { name: "Issue embed token" }));
  const dialog = within(await screen.findByRole("dialog"));
  await user.type(dialog.getByLabelText(/User/), "Analyst");
  await user.click(dialog.getByRole("combobox", { name: /Project/ }));
  await user.click(await screen.findByRole("option", { name: "Operations" }));
  await user.click(dialog.getByLabelText("Query"));
  const lifetime = dialog.getByLabelText(/Lifetime/);
  await user.type(lifetime, "1");
  expect(dialog.getByRole("button", { name: "Issue embed token" })).toBeDisabled();
  await user.type(lifetime, "5");
  await user.type(dialog.getByLabelText("Row security role"), "North");
  await user.click(dialog.getByRole("button", { name: "Issue embed token" }));
  await waitFor(() => expect(qc.getQueryState(["embed-tokens", "acme"])?.status).toBe("error"));
  const tokenField = await dialog.findByRole("textbox", { name: "Embed token" });
  const mappingField = dialog.getByRole("textbox", { name: "Mapping identity" });
  expect(tokenField).toHaveValue("shown-once");
  expect(mappingField).toHaveValue(mappingIdentity);
  expect(tokenField).toHaveAttribute("readonly");
  expect(mappingField).toHaveAttribute("readonly");
  expect(embedTokensApi.mint).toHaveBeenCalledWith({
    tenant_id: "acme", user_identity: "Analyst", project_ids: ["project"],
    capabilities: ["query"], expiry_minutes: 15, rls: { role: "North" },
  });
  await user.click(dialog.getByRole("button", { name: "Close" }));
  expect(await screen.findByText("Could not load embed tokens.")).toBeInTheDocument();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByDisplayValue("shown-once")).toBeNull();
  expect(screen.queryByDisplayValue(mappingIdentity)).toBeNull();
  localStorage.removeItem("tenant_id");
});
