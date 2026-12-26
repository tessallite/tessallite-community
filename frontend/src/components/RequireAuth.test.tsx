import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import axios from "axios";
import api, { authApi, systemSettingsApi, waitForLogout } from "../api/client";
import { SESSION_AUTHENTICATED_EVENT, setSessionExpiry } from "../api/auth";
import { useBuilderStore } from "../store/builderStore";
import * as defaults from "../api/systemDefaults";
import settings from "../api/browserDefaults.fixture.json";
import RequireAuth from "./RequireAuth";

const meMock = vi.spyOn(authApi, "me");
const systemListMock = vi.spyOn(systemSettingsApi, "list");
const refreshSystemDefaults = vi.spyOn(defaults, "refreshSystemDefaults");
const authenticated = vi.fn();
const originalAdapter = api.defaults.adapter;
const logouts: unknown[] = [];

function serveDefaults(status: number, pending?: Promise<void>) {
  const started = Promise.withResolvers<void>();
  api.defaults.adapter = async (config) => {
    const response = { data: {}, status: 200, statusText: "", headers: {}, config };
    if (config.url?.endsWith("/logout/session")) {
      logouts.push(config.data);
      return { ...response, status: 204 };
    }
    if (config.url?.endsWith("/browser-defaults")) {
      started.resolve();
      await pending;
      if (status !== 200) {
        throw new axios.AxiosError(String(status), "ERR_BAD_RESPONSE", config, null, { ...response, status });
      }
      return { ...response, data: settings };
    }
    return { ...response, data: { items: [] } };
  };
  return started.promise;
}

function setCookie(value: string) {
  Object.defineProperty(document, "cookie", { writable: true, value });
}

function renderWithRouter(cookiePresent: boolean, role?: string, tenantId?: string) {
  setCookie(cookiePresent ? "browser_csrf_token=test-csrf" : "");
  if (role) localStorage.setItem("user_role", role);
  if (tenantId) localStorage.setItem("tenant_id", tenantId);

  return render(
    <MemoryRouter initialEntries={["/dashboard"]}>
      <Routes>
        <Route
          path="/dashboard"
          element={
            <RequireAuth>
              <div data-testid="protected">Protected Content</div>
            </RequireAuth>
          }
        />
        <Route path="/login" element={<div data-testid="login">Login Page</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("RequireAuth", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    logouts.length = 0;
    serveDefaults(200);
    window.addEventListener(SESSION_AUTHENTICATED_EVENT, authenticated);
  });

  afterEach(async () => {
    await waitForLogout();
    window.removeEventListener(SESSION_AUTHENTICATED_EVENT, authenticated);
    api.defaults.adapter = originalAdapter;
    setCookie("");
    localStorage.clear();
  });

  it("renders children only after the server confirms the session", async () => {
    renderWithRouter(true);
    // Fail-closed: nothing protected is shown until /users/me resolves.
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId("protected")).toBeInTheDocument(),
    );
    expect(meMock).toHaveBeenCalledOnce();
  });

  it("redirects to /login when no csrf_token cookie (never calls the server)", async () => {
    renderWithRouter(false);
    await waitFor(() =>
      expect(screen.getByTestId("login")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
    expect(meMock).not.toHaveBeenCalled();
  });

  it("redirects to /login when a forged cookie fails server validation", async () => {
    // A cookie can be forged (not HttpOnly); the server rejects the session.
    meMock.mockRejectedValueOnce({ response: { status: 401 } });
    renderWithRouter(true);
    await waitFor(() =>
      expect(screen.getByTestId("login")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
    expect(meMock).toHaveBeenCalledOnce();
  });

  // Bug-7318 regression: a system-admin session (no tenant_id) must be admitted
  // via the system probe, NOT /users/me — /users/me is tenant-scoped and 500s
  // for the __system__ session, which would lock every system admin out.
  it("validates a system-admin session via the system endpoint, not /users/me", async () => {
    renderWithRouter(true, "system_admin");
    await waitFor(() =>
      expect(screen.getByTestId("protected")).toBeInTheDocument(),
    );
    expect(systemListMock).toHaveBeenCalledOnce();
    expect(meMock).not.toHaveBeenCalled();
  });

  it("fails closed when the system-admin session probe is rejected", async () => {
    // A forged cookie + forged localStorage role hits /system/settings
    // (require_system_admin); the server rejects it, so the guard redirects.
    systemListMock.mockRejectedValueOnce({ response: { status: 401 } });
    renderWithRouter(true, "system_admin");
    await waitFor(() =>
      expect(screen.getByTestId("login")).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
  });

  it("uses /users/me (not the system probe) for a system_admin who still has a tenant_id", async () => {
    // A tenant-scoped user whose role happens to be system_admin but who has a
    // stored tenant_id is a tenant session; validate via /users/me.
    renderWithRouter(true, "system_admin", "acme-demo");
    await waitFor(() =>
      expect(screen.getByTestId("protected")).toBeInTheDocument(),
    );
    expect(meMock).toHaveBeenCalledOnce();
    expect(systemListMock).not.toHaveBeenCalled();
  });

  it.each(["system_admin", "viewer"])("rejects %s when defaults return 401 after validation", async (role) => {
    serveDefaults(401);
    renderWithRouter(true, role);
    await screen.findByTestId("login");
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
    expect(authenticated).not.toHaveBeenCalled();
    expect(logouts).toHaveLength(1);
  });

  it("warns before the session ends while an earlier error is still open", async () => {
    meMock.mockResolvedValue({ id: "u1", email: "a@b.c", role: "member" } as never);
    const refresh = vi.spyOn(authApi, "refresh").mockRejectedValue(new Error("network"));
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      renderWithRouter(true);
      await screen.findByTestId("protected");
      setSessionExpiry(100);
      useBuilderStore.getState().setGlobalMessage("Save failed", "error");
      await vi.advanceTimersByTimeAsync(15_000);
      expect(refresh).toHaveBeenCalled();
      const { globalMessage, globalNotice } = useBuilderStore.getState();
      expect(globalMessage?.text).toBe("Save failed");
      expect(globalNotice?.severity).toBe("warning");
    } finally {
      vi.useRealTimers();
      refresh.mockRestore();
      useBuilderStore.getState().reset();
    }
  });

  it("waits for browser defaults before admitting the viewer", async () => {
    const release = Promise.withResolvers<void>();
    const started = serveDefaults(200, release.promise);
    renderWithRouter(true, "viewer");
    await started;
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
    release.resolve();
    await screen.findByTestId("protected");
    expect(systemListMock).not.toHaveBeenCalled();
    expect(defaults.getSystemDefaults()).toEqual(settings);
  });

  it("admits a validated administrator with cached defaults during an outage", async () => {
    await defaults.refreshSystemDefaults();
    serveDefaults(503);
    renderWithRouter(true, "system_admin");
    await screen.findByTestId("protected");
    expect(refreshSystemDefaults).toHaveBeenCalledTimes(2);
    expect(defaults.getSystemDefaults()).toEqual(settings);
    expect(authenticated).toHaveBeenCalledOnce();
  });

  it("does not start loading settings for a sign-in replaced during the probe", async () => {
    const probe = Promise.withResolvers<Awaited<ReturnType<typeof authApi.me>>>();
    meMock.mockReturnValueOnce(probe.promise);
    renderWithRouter(true);
    setCookie("browser_csrf_token=replacement");
    probe.resolve({} as Awaited<ReturnType<typeof authApi.me>>);
    await screen.findByTestId("login");
    expect(refreshSystemDefaults).not.toHaveBeenCalled();
    expect(authenticated).not.toHaveBeenCalled();
  });

  it.each([false, true])("preserves a replacement sign-in during defaults loading (unmount=%s)", async (unmount) => {
    const release = Promise.withResolvers<void>();
    const started = serveDefaults(200, release.promise);
    const view = renderWithRouter(true, "viewer");
    await started;
    setCookie("browser_csrf_token=replacement");
    localStorage.setItem("tenant_id", "replacement");
    if (unmount) view.unmount();
    release.resolve();
    if (unmount) {
      await Promise.allSettled([refreshSystemDefaults.mock.results[0].value]);
    } else {
      await screen.findByTestId("login");
    }
    expect(screen.queryByTestId("protected")).not.toBeInTheDocument();
    expect(authenticated).not.toHaveBeenCalled();
    expect(localStorage.getItem("tenant_id")).toBe("replacement");
    expect(logouts).toEqual([]);
  });

  it("does not refresh system defaults when not authenticated", async () => {
    renderWithRouter(false, "system_admin");
    await waitFor(() =>
      expect(screen.getByTestId("login")).toBeInTheDocument(),
    );
    expect(refreshSystemDefaults).not.toHaveBeenCalled();
    expect(systemListMock).not.toHaveBeenCalled();
  });
});
