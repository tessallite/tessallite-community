import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, MemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import SessionExpiredOverlay from "./SessionExpiredOverlay";
import { dispatchSessionAuthenticated, dispatchSessionExpired } from "../api/auth";

import Login from "../pages/Login";
import SsoCallback from "../pages/SsoCallback";
import { authApi, LegacyLogoutPendingError, waitForLogout } from "../api/client";
import { saveSsoReturn } from "../auth/signInReturn";

vi.mock("../api/client", () => ({
  authApi: { login: vi.fn(), me: vi.fn(async () => ({ role: "member" })) },
  ssoApi: { getBackends: vi.fn(async () => ({})) },
  waitForLogout: vi.fn().mockResolvedValue(undefined),
  LegacyLogoutPendingError: class extends Error {},
  LogoutUnconfirmedError: class extends Error {},
}));

afterEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  document.cookie = "browser_csrf_token=; max-age=0";
});

describe("session expiry notification lifecycle", () => {
  it("shows expiry for a protected session and clears it on server-confirmed authentication", () => {
    render(<MemoryRouter initialEntries={["/dashboard"]}><SessionExpiredOverlay /></MemoryRouter>);
    act(dispatchSessionExpired);
    expect(screen.getByText("Session Expired")).toBeInTheDocument();
    act(dispatchSessionAuthenticated);
    expect(screen.queryByText("Session Expired")).not.toBeInTheDocument();
  });

  it.each(["/login", "/sso/callback"])("never presents an active-session warning on %s", (path) => {
    render(<MemoryRouter initialEntries={[path]}><SessionExpiredOverlay /></MemoryRouter>);
    act(dispatchSessionExpired);
    expect(screen.queryByText("Session Expired")).not.toBeInTheDocument();
  });
});

it("keeps the expired page through sign-in failures and returns after successful login", async () => {
  vi.mocked(waitForLogout).mockRejectedValueOnce(new LegacyLogoutPendingError());
  localStorage.setItem("tenant_id", "acme");
  const router = createMemoryRouter([
    { path: "/dashboard", element: <SessionExpiredOverlay /> },
    { path: "/login", element: <Login /> },
  ], { initialEntries: ["/dashboard?project=sales#chart"] });
  render(<RouterProvider router={router} />);
  act(dispatchSessionExpired);
  fireEvent.click(screen.getByRole("button", { name: "Sign In" }));
  await screen.findByText(/sign-out is pending/i);
  fireEvent.change(screen.getByLabelText(/^Email/), { target: { value: "member@example.com" } });
  fireEvent.change(screen.getByLabelText(/^Password/), { target: { value: "example" } });
  const submit = screen.getByRole("button", { name: "Sign In" });
  for (const [status, detail, message] of [
    [401, "private", /check your workspace/i],
    [429, "private", /temporarily locked/i],
    [503, "private", /sign-in service is unavailable/i],
  ] as const) {
    vi.mocked(authApi.login).mockRejectedValueOnce({ isAxiosError: true, response: { status, data: { detail } } });
    fireEvent.click(submit);
    await screen.findByText(message);
  }
  vi.mocked(authApi.login).mockImplementationOnce(async () => {
    document.cookie = "browser_csrf_token=kept";
    return { role: "member" };
  });
  fireEvent.click(submit);
  await waitFor(() => expect(router.state.location).toMatchObject({
    pathname: "/dashboard", search: "?project=sales", hash: "#chart",
  }));
  router.dispose();
});

it.each([["acme", "/report"], ["different", "/"]])("returns from SSO only within the same workspace (%s)", async (tenant, expected) => {
  saveSsoReturn({ path: "/report", tenant: "acme" });
  const router = createMemoryRouter([
    { path: "/sso/callback", element: <SsoCallback /> },
    { path: "*", element: <div /> },
  ], { initialEntries: ["/sso/callback?tenant_id=" + tenant] });
  render(<RouterProvider router={router} />);
  await waitFor(() => expect(router.state.location.pathname).toBe(expected));
  router.dispose();
});

it.each([
  ["cannot be verified", "browser_csrf_token=kept", /single sign-on failed/i],
  ["was not kept by the browser", "", /did not keep it/i],
])("returns to sign-in with a message when the SSO session %s", async (_, cookie, message) => {
  document.cookie = cookie;
  vi.mocked(authApi.me).mockRejectedValueOnce(new Error());
  const router = createMemoryRouter([
    { path: "/sso/callback", element: <SsoCallback /> },
    { path: "/login", element: <Login /> },
  ], { initialEntries: ["/sso/callback?tenant_id=acme"] });
  render(<RouterProvider router={router} />);
  await screen.findByText(message);
  router.dispose();
});
