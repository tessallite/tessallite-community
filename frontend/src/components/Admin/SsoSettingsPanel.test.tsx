import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Bug-9308: the GCP IAM status line already stated env-only configuration
// (sso.gcpIamOn/Off) but offered no help link — the only missing piece per
// the honest-label disposition. No audience/domain fields are added (that
// needs a backend config API, out of scope).

const getConfigMock = vi.fn();
const getBackendsMock = vi.fn();

vi.mock("../../api/client", () => ({
  ssoApi: {
    getConfig: () => getConfigMock(),
    getBackends: () => getBackendsMock(),
    putConfig: vi.fn(),
    getSamlMetadata: vi.fn(),
    createSigninLink: vi.fn(),
    revokeSigninLink: vi.fn(),
  },
}));

import userEvent from "@testing-library/user-event";
import { ssoApi } from "../../api/client";
import SsoSettingsPanel from "./SsoSettingsPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SsoSettingsPanel />
    </QueryClientProvider>,
  );
}

describe("SsoSettingsPanel GCP IAM honest-label help link (Bug-9308)", () => {
  beforeEach(() => {
    getConfigMock.mockReset().mockResolvedValue({ issuer: "", client_id: "", client_secret_set: false, metadata_url: "" });
    getBackendsMock.mockReset();
  });

  it("shows a help link next to the GCP IAM status pointing at the SSO configuration help page", async () => {
    getBackendsMock.mockResolvedValue({ gcp_iam_enabled: false, ldap_enabled: false });
    renderPanel();

    const link = await screen.findByRole("link", { name: /help/i });
    expect(link).toHaveAttribute("href", "/help/admin/sso-configuration.html");
  });

  it("still shows the honest env-only status text regardless of on/off state", async () => {
    getBackendsMock.mockResolvedValue({ gcp_iam_enabled: true, ldap_enabled: false });
    renderPanel();

    expect(await screen.findByText(/set on the server, not in this form/i)).toBeTruthy();
  });
});

it("keeps inherited OIDC out of a SAML edit and allows clearing the inherited issuer", async () => {
  const effective = {
    issuer: "https://login.example", client_id: "shared", oidc_enabled: true, oidc_inherited: true,
    idp_metadata_url: "https://saml.example", saml_enabled: true, saml_inherited: true,
  };
  const config = { oidc: {}, saml: {}, effective };
  getConfigMock.mockResolvedValue(config);
  getBackendsMock.mockResolvedValue({});
  vi.mocked(ssoApi.putConfig).mockResolvedValue({
    ...config, effective: { ...effective, idp_metadata_url: "", saml_enabled: false },
  });
  const user = userEvent.setup();
  renderPanel();
  const issuer = await screen.findByDisplayValue(effective.issuer);
  await user.clear(screen.getByDisplayValue(effective.idp_metadata_url));
  await user.click(screen.getByRole("button", { name: "Save SSO settings" }));
  await screen.findByText("SAML is off.");
  expect(ssoApi.putConfig).toHaveBeenCalledWith({ saml: { idp_metadata_url: "" } });
  await user.clear(issuer);
  await user.click(screen.getByRole("button", { name: "Save SSO settings" }));
  expect(ssoApi.putConfig).toHaveBeenLastCalledWith({ oidc: { issuer: "", client_id: "" } });
});

it("blocks changes when SSO cannot be loaded", async () => {
  getConfigMock.mockRejectedValueOnce({ response: { data: { detail: "Settings unavailable" } } });
  getBackendsMock.mockResolvedValue({});
  renderPanel();
  expect(await screen.findByText("Settings unavailable")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save SSO settings" })).toBeNull();
});

it("saves the tenant's SAML attribute names and OIDC groups claim without touching the providers", async () => {
  const effective = {
    issuer: "https://login.example", client_id: "shared", oidc_enabled: true, oidc_inherited: true,
    idp_metadata_url: "https://saml.example", saml_enabled: true, saml_inherited: false,
  };
  const config = { oidc: {}, saml: { idp_metadata_url: "https://saml.example", groups_attribute: "memberOf" }, effective };
  getConfigMock.mockResolvedValue(config);
  getBackendsMock.mockResolvedValue({});
  vi.mocked(ssoApi.putConfig).mockReset().mockResolvedValue(config);
  const user = userEvent.setup();
  renderPanel();
  const groups = await screen.findByLabelText("SAML groups attribute");
  expect(groups).toHaveValue("memberOf");
  await user.clear(groups);
  await user.type(groups, "roles");
  await user.type(screen.getByLabelText("SAML service provider entity ID"), "urn:tessallite:acme");
  await user.type(screen.getByLabelText("OIDC groups claim"), "team_groups");
  await user.click(screen.getByRole("button", { name: "Save SSO settings" }));
  expect(ssoApi.putConfig).toHaveBeenCalledWith({
    oidc: { groups_claim: "team_groups" },
    saml: { groups_attribute: "roles", sp_entity_id: "urn:tessallite:acme" },
  });
});

it("downloads the workspace's SAML metadata for its saved settings only", async () => {
  const effective = {
    issuer: "", client_id: "", oidc_enabled: false, oidc_inherited: false,
    idp_metadata_url: "https://saml.example", saml_enabled: true, saml_inherited: false,
  };
  getConfigMock.mockResolvedValue({ oidc: {}, saml: { idp_metadata_url: "https://saml.example" }, effective });
  getBackendsMock.mockResolvedValue({});
  const metadata = new Blob(["<EntityDescriptor/>"], { type: "application/xml" });
  vi.mocked(ssoApi.getSamlMetadata).mockReset().mockResolvedValue(metadata);
  const createObjectURL = vi.fn((blob: Blob) => `blob:${blob.size}`);
  Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const user = userEvent.setup();
  renderPanel();

  const download = await screen.findByRole("button", { name: "Download SAML service provider metadata" });
  const entityId = screen.getByLabelText("SAML service provider entity ID");
  await user.type(entityId, "urn:tessallite:acme");
  expect(download).toBeDisabled();
  await user.clear(entityId);
  await user.click(download);

  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(ssoApi.getSamlMetadata).toHaveBeenCalledTimes(1);
  expect(createObjectURL).toHaveBeenCalledWith(metadata);
  click.mockRestore();
});

it("creates a private sign-in link once, and revoking it clears the link and its confirmation", async () => {
  const config = { oidc: {}, saml: {}, effective: {}, signin_link_set: false };
  getConfigMock.mockResolvedValue(config);
  getBackendsMock.mockResolvedValue({});
  vi.mocked(ssoApi.createSigninLink).mockResolvedValue({
    token: "sso_secret", path: "/login?tenant=acme#key=sso_secret",
  });
  vi.mocked(ssoApi.revokeSigninLink).mockResolvedValue({ status: "revoked" });
  const user = userEvent.setup();
  renderPanel();
  await screen.findByText("No private sign-in link is set.");
  await user.click(screen.getByRole("button", { name: "Create sign-in link" }));
  const link = `${window.location.origin}/login?tenant=acme#key=sso_secret`;
  expect(await screen.findByDisplayValue(link)).toBeTruthy();
  expect(screen.getByText(/Sign-in link created/)).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Revoke sign-in link" }));
  await screen.findByText("No private sign-in link is set.");
  expect(screen.queryByText(/Sign-in link created/)).toBeNull();
  expect(screen.queryByDisplayValue(link)).toBeNull();
});

it("holds provider and link writes while one is running and keeps both results", async () => {
  const config = { oidc: {}, saml: {}, effective: {}, signin_link_set: false };
  getConfigMock.mockResolvedValue(config);
  getBackendsMock.mockResolvedValue({});
  const created = Promise.withResolvers<{ token: string; path: string }>();
  vi.mocked(ssoApi.createSigninLink).mockReturnValue(created.promise);
  const saved = Promise.withResolvers<Awaited<ReturnType<typeof ssoApi.putConfig>>>();
  vi.mocked(ssoApi.putConfig).mockReturnValue(saved.promise);
  const user = userEvent.setup();
  renderPanel();
  await screen.findByText("No private sign-in link is set.");
  await user.type(screen.getByLabelText("SAML IdP metadata URL"), "https://saml.example");

  await user.click(screen.getByRole("button", { name: "Create sign-in link" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Save SSO settings" })).toBeDisabled());
  await act(async () => created.resolve({ token: "sso_secret", path: "/login?tenant=acme#key=sso_secret" }));
  await screen.findByText("A private sign-in link is active.");
  await waitFor(() => expect(screen.getByRole("button", { name: "Save SSO settings" })).toBeEnabled());

  await user.click(screen.getByRole("button", { name: "Save SSO settings" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Replace sign-in link" })).toBeDisabled());
  expect(screen.getByRole("button", { name: "Revoke sign-in link" })).toBeDisabled();
  await act(async () => saved.resolve({
    oidc: {}, saml: { idp_metadata_url: "https://saml.example" },
    effective: { idp_metadata_url: "https://saml.example", saml_enabled: true }, signin_link_set: true,
  }));
  await screen.findByText("SSO settings saved.");
  expect(screen.getByText("A private sign-in link is active.")).toBeInTheDocument();
  expect(screen.getByDisplayValue("https://saml.example")).toBeInTheDocument();
});
