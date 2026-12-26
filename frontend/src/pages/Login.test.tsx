import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import enAdmin from "../i18n/en/admin.json";
import arAdmin from "../i18n/ar/admin.json";
import deAdmin from "../i18n/de/admin.json";
import esAdmin from "../i18n/es/admin.json";
import frAdmin from "../i18n/fr/admin.json";
import jaAdmin from "../i18n/ja/admin.json";
import ptAdmin from "../i18n/pt/admin.json";
import zhAdmin from "../i18n/zh/admin.json";

// The SSO backends probe is irrelevant to the about line; keep its promise
// from ever resolving so it cannot fire a setState after the test ends.
const ssoMocks = vi.hoisted(() => ({
  getBackends: vi.fn(() => new Promise(() => {})),
}));
vi.mock("../api/client", () => ({
  ssoApi: ssoMocks,
  authApi: {
    login: vi.fn(async () => {
      document.cookie = "browser_csrf_token=kept";
      return { role: "member" };
    }),
    systemLogin: vi.fn(async () => ({ role: "system_admin" })),
    me: vi.fn(async () => ({ role: "member" })),
  },
  waitForLogout: vi.fn().mockResolvedValue(undefined),
  LegacyLogoutPendingError: class extends Error {},
  LogoutUnconfirmedError: class extends Error {},
}));

const BUILD_VARS = [
  "VITE_TESSALLITE_VERSION",
  "VITE_DEPLOYMENT_TYPE",
  "VITE_BUILD_COMMIT_HASH",
] as const;

function clearBuildVars() {
  for (const key of BUILD_VARS) delete process.env[key];
}

function setBuildVars(vars: Partial<Record<(typeof BUILD_VARS)[number], string>>) {
  clearBuildVars();
  Object.assign(process.env, vars);
}

// Login.tsx reads the build variables into module-level constants at import
// time (Vite bakes them in at build), so each scenario re-imports the module
// after setting the env — the same pattern as EndpointsPanel.test.tsx.
function LocationProbe() {
  const { search, hash } = useLocation();
  return <output data-testid="location">{search}{hash}</output>;
}

async function renderLogin(initialEntry: string | { pathname: string; state: unknown } = "/login") {
  vi.resetModules();
  const { default: Login } = await import("./Login");
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Login />
      <LocationProbe />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  clearBuildVars();
  ssoMocks.getBackends.mockReset();
  ssoMocks.getBackends.mockImplementation(() => new Promise(() => {}));
});
afterEach(() => {
  clearBuildVars();
  document.cookie = "browser_csrf_token=; max-age=0";
});

// Bug-19640: the browser drops the HTTPS-only cookies on a plain HTTP address.
describe("an accepted sign-in the browser did not keep", () => {
  const plainEdge = "http://reports-server:3000";
  const https = "https://reports-server:3443";

  async function submit(system = false) {
    if (system) fireEvent.click(screen.getByRole("button", { name: /system admin/i }));
    else fireEvent.change(screen.getByLabelText(/workspace/i), { target: { value: "acme" } });
    fireEvent.change(screen.getByLabelText(/^Email/), { target: { value: "member@example.com" } });
    fireEvent.change(screen.getByLabelText(/^Password/), { target: { value: "example" } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Sign In" })); });
  }

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    localStorage.clear();
  });

  it.each([
    ["the add-in address", { edge: plainEdge, addin: https }, false, https],
    ["the HTTPS web address", { edge: "https://bi.example.com", addin: https }, false, "https://bi.example.com"],
    ["the administrator sign-in", { edge: plainEdge, addin: https }, true, https],
    ["no link without a configured address", undefined, false, null],
    ["no link for the localhost default", { addin: "https://localhost:3443" }, false, null],
  ])("says so with %s", async (_, endpoints, system, link) => {
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "");
    vi.stubEnv("VITE_PLUGIN_PUBLIC_URL", "");
    vi.stubGlobal("tessallitePublicEndpoints", endpoints);
    await renderLogin();
    const { authApi } = await import("../api/client");
    if (!system) vi.mocked(authApi.login).mockResolvedValueOnce({ role: "member" } as never);
    await submit(system);
    expect(await screen.findByText(/did not keep it.*HTTPS address/i)).toBeInTheDocument();
    if (link) expect(screen.getByRole("link", { name: link })).toHaveAttribute("href", link);
    else expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(localStorage.getItem("user_role")).toBeNull();
  });

  it("stays silent about it when the password is refused", async () => {
    vi.stubGlobal("tessallitePublicEndpoints", { edge: plainEdge, addin: https });
    await renderLogin();
    const { authApi } = await import("../api/client");
    vi.mocked(authApi.login).mockRejectedValueOnce({ isAxiosError: true, response: { status: 401 } });
    await submit();
    expect(await screen.findByText(/check your workspace/i)).toBeInTheDocument();
    expect(screen.queryByText(/did not keep it/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: https })).not.toBeInTheDocument();
  });
});

it("signs in with the configured Community viewer account", async () => {
  setBuildVars({ VITE_DEPLOYMENT_TYPE: "Community Edition" });
  const viewer = { tenant_id: "demo", email: "visitor@example.invalid", password: "viewer-fixture" };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => ({
    ok: url === "/demo-login.json",
    json: async () => viewer,
  })));
  try {
    await renderLogin();
    const signIn = await screen.findByRole("button", { name: /sign in to demo/i });
    await act(async () => { fireEvent.click(signIn); });
    const { authApi } = await import("../api/client");
    await waitFor(() => expect(localStorage.getItem("user_role")).toBe("member"));
    expect(authApi.login).toHaveBeenCalledWith(viewer);
  } finally {
    vi.unstubAllGlobals();
    localStorage.clear();
  }
});

describe("Login about line (Bug-9558)", () => {
  it.each([
    "Dev Stack",
    "Community Edition",
    "Enterprise Edition",
    "Cloud Edition",
  ])("renders the exact about line for %s", async (type) => {
    setBuildVars({
      VITE_TESSALLITE_VERSION: "1.1.6",
      VITE_DEPLOYMENT_TYPE: type,
      // Longer than 13 chars on purpose: the line must show the first 13.
      VITE_BUILD_COMMIT_HASH: "abcdef1234567890",
    });
    await renderLogin();
    expect(
      screen.getByText(`Tessallite ${type} v1.1.6 [abcdef1234567]`),
    ).toBeInTheDocument();
  });

  // Bug-9558 DR-02: this test used to assert "Tessallite vunknown" (a
  // malformed string — the template's literal " v" prefix had no space
  // before the substituted "unknown" fallback) as the CORRECT degraded
  // output. That was the actual production behavior of every real deploy,
  // since no Dockerfile/compose/deploy script supplied the three build vars.
  // The fix omits the version portion entirely when unset, exactly like the
  // deployment-type and commit-hash portions already do.
  it("falls back gracefully when no build variable is set", async () => {
    await renderLogin();
    const about = screen.getByTestId("login-about");
    expect(about.textContent).toBe("Tessallite");
    expect(about.textContent).not.toMatch(/undefined|null|unknown/i);
    expect(about.textContent).not.toContain("[");
  });

  it("omits the hash portion when only the hash variable is unset", async () => {
    setBuildVars({
      VITE_TESSALLITE_VERSION: "2.0.0",
      VITE_DEPLOYMENT_TYPE: "Enterprise Edition",
    });
    await renderLogin();
    expect(
      screen.getByText("Tessallite Enterprise Edition v2.0.0"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("login-about").textContent).not.toContain("[");
  });

  it("omits the deployment type portion when only it is unset", async () => {
    setBuildVars({
      VITE_TESSALLITE_VERSION: "2.0.0",
      VITE_BUILD_COMMIT_HASH: "abcdef1234567890",
    });
    await renderLogin();
    expect(
      screen.getByText("Tessallite v2.0.0 [abcdef1234567]"),
    ).toBeInTheDocument();
  });

  // Bug-9558 R2-07: the frontend image is one Community/Enterprise
  // runtime license-flip, so the build-time VITE_DEPLOYMENT_TYPE label can be
  // stale (e.g. a Community bundle with an Enterprise license installed).
  // Per user decision 2026-08-24, install.sh writes a static /edition.json
  // artifact; Login.tsx fetches it once and overrides the label when present.
  describe("edition.json override (R2-07)", () => {
    const originalFetch = global.fetch;

    afterEach(() => {
      global.fetch = originalFetch;
    });

    it("overrides the build-time deployment type with the installed edition", async () => {
      setBuildVars({
        VITE_TESSALLITE_VERSION: "1.1.6",
        VITE_DEPLOYMENT_TYPE: "Community Edition",
        VITE_BUILD_COMMIT_HASH: "abcdef1234567890",
      });
      global.fetch = vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ edition: "enterprise", activated: true }),
      }) as unknown as typeof fetch;

      await renderLogin();

      await waitFor(() =>
        expect(
          screen.getByText("Tessallite Enterprise Edition v1.1.6 [abcdef1234567]"),
        ).toBeInTheDocument(),
      );
    });

    it("keeps the build-time label when edition.json is absent (404)", async () => {
      setBuildVars({
        VITE_TESSALLITE_VERSION: "1.1.6",
        VITE_DEPLOYMENT_TYPE: "Community Edition",
      });
      global.fetch = vi.fn().mockResolvedValue({ ok: false }) as unknown as typeof fetch;

      await renderLogin();

      await waitFor(() =>
        expect(
          screen.getByText("Tessallite Community Edition v1.1.6"),
        ).toBeInTheDocument(),
      );
    });

    it("keeps the build-time label when the fetch itself fails", async () => {
      setBuildVars({
        VITE_TESSALLITE_VERSION: "1.1.6",
        VITE_DEPLOYMENT_TYPE: "Community Edition",
      });
      global.fetch = vi.fn().mockRejectedValue(new Error("network error")) as unknown as typeof fetch;

      await renderLogin();

      await waitFor(() =>
        expect(
          screen.getByText("Tessallite Community Edition v1.1.6"),
        ).toBeInTheDocument(),
      );
    });

    // Bug-9578 (R3-06, round-2 recheck): formatEditionLabel used to blindly
    // title-case whatever string /api/v1/edition returned, so an internal
    // license state (e.g. "internal-unlimited", "unactivated") would leak to
    // the login page as "Internal-unlimited Edition". The allow-list must
    // recognise the finite known domain (community, enterprise,
    // internal-unlimited) and keep the build-time label for anything else.
    it("keeps the build-time label for an unrecognised edition string instead of title-casing it", async () => {
      setBuildVars({
        VITE_TESSALLITE_VERSION: "1.1.6",
        VITE_DEPLOYMENT_TYPE: "Community Edition",
      });
      global.fetch = vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ edition: "unactivated", activated: false }),
      }) as unknown as typeof fetch;

      await renderLogin();

      await waitFor(() =>
        expect(
          screen.getByText("Tessallite Community Edition v1.1.6"),
        ).toBeInTheDocument(),
      );
      expect(screen.queryByText(/Unactivated/)).not.toBeInTheDocument();
    });

    it("recognises the internal-unlimited edition without title-casing it raw", async () => {
      setBuildVars({
        VITE_TESSALLITE_VERSION: "1.1.6",
        VITE_DEPLOYMENT_TYPE: "Dev Stack",
      });
      global.fetch = vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ edition: "internal-unlimited", activated: false }),
      }) as unknown as typeof fetch;

      await renderLogin();

      await waitFor(() =>
        expect(
          screen.getByText("Tessallite Internal Edition v1.1.6"),
        ).toBeInTheDocument(),
      );
    });
  });

  it("defines login.about in en and every other locale", () => {
    const bundles = [
      enAdmin,
      arAdmin,
      deAdmin,
      esAdmin,
      frAdmin,
      jaAdmin,
      ptAdmin,
      zhAdmin,
    ];
    for (const bundle of bundles) {
      expect(bundle["login.about"]).toBe(
        "Tessallite{{deploymentType}}{{version}}{{commitHash}}",
      );
    }
  });
});

it("shows workspace single sign-on only from that workspace's private link", async () => {
  const discovery = Promise.withResolvers<unknown>();
  ssoMocks.getBackends.mockReturnValueOnce(discovery.promise);
  try {
    await renderLogin("/login?tenant=acme#key=sso-secret");
    expect(ssoMocks.getBackends).toHaveBeenCalledWith("acme", "sso-secret");
    expect(screen.getByTestId("location").textContent).toBe("?tenant=acme");
    expect(screen.queryByRole("button", { name: /sign in with saml/i })).not.toBeInTheDocument();
    await act(async () => discovery.resolve({
      workspace_verified: true, saml_enabled: true, oidc_enabled: false,
    }));
    expect(screen.getByRole("button", { name: /sign in with saml/i })).toBeInTheDocument();
    expect((screen.getByLabelText(/workspace/i) as HTMLInputElement).value).toBe("acme");
  } finally {
    localStorage.clear();
  }
});

it("keeps the link key out of diagnostics when provider discovery fails", async () => {
  const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  try {
    ssoMocks.getBackends.mockRejectedValueOnce({ config: { headers: { "X-Tessallite-Signin-Key": "private-key" } } });
    await renderLogin("/login?tenant=acme#key=private-key");
    await waitFor(() => expect(warn).toHaveBeenCalled());
    expect(JSON.stringify(warn.mock.calls)).not.toContain("private-key");
    expect(screen.getByTestId("location").textContent).toBe("?tenant=acme");
  } finally {
    warn.mockRestore();
  }
});

it("does not ask for workspace backends without a private link", async () => {
  await renderLogin("/login");
  expect(ssoMocks.getBackends).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: /sign in with saml/i })).not.toBeInTheDocument();
});

it("confirms on the sign-in page that every session was signed out", async () => {
  await renderLogin({ pathname: "/login", state: { signedOutEverywhere: true } });
  expect(await screen.findByText(/signed out of every session/i)).toBeInTheDocument();
});
