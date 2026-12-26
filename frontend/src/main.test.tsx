import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { isCancelledError, useQuery } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { useTheme } from "@mui/material";
import AccountMenuButton from "./components/AccountMenuButton";
import { ConfirmProvider } from "./components/Confirm";
import RequireAuth from "./components/RequireAuth";
import SessionExpiredOverlay from "./components/SessionExpiredOverlay";
import { useTenantBranding } from "./hooks/useTenantBranding";
import { queryClient } from "./api/queryClient";
import { setSessionExpiry } from "./api/auth";
import { useConversationStore } from "@tessallite/shared-ui/stores/conversationStore";
import { useBuilderStore } from "./store/builderStore";

const api = vi.hoisted(() => ({ me: vi.fn(), branding: vi.fn(), logout: vi.fn() }));
vi.mock("./api/client", () => ({
  authApi: {
    me: (...args: unknown[]) => api.me(...args),
    logout: () => api.logout(),
  },
  systemSettingsApi: { list: vi.fn().mockResolvedValue([]) },
  brandingApi: { get: (...args: unknown[]) => api.branding(...args) },
}));
vi.mock("react-dom/client", () => ({ default: { createRoot: () => ({ render: vi.fn() }) } }));

function Header() {
  const branding = useTenantBranding().data;
  const theme = useTheme();
  return <div>{branding?.app_title ?? "Default title"} {theme.palette.primary.main}</div>;
}

function SessionData() {
  const me = useQuery({ queryKey: ["me"], queryFn: () => api.me() });
  const conversationId = useConversationStore((s) => s.activeConversationId);
  const turns = useQuery({
    queryKey: ["turns", "project", conversationId],
    queryFn: async () => [] as string[],
    enabled: !!conversationId,
  });
  return <div>{me.data?.role} {turns.data?.join(" ")}</div>;
}

// Keep the real root, QueryClient, theme, protected route gate and branding hook.
// The route contents stand in for the large Explorer/Builder consumer trees.
vi.mock("./App", () => ({
  default: function AppProbe() {
    return <ConfirmProvider><MemoryRouter initialEntries={[window.location.pathname]}>
      <SessionExpiredOverlay />
      <Routes>
        <Route path="/login" element={<div>Public sign-in</div>} />
        <Route path="/session-test" element={<RequireAuth>
          <SessionData /><AccountMenuButton />
        </RequireAuth>} />
        <Route path="*" element={<RequireAuth><Header /></RequireAuth>} />
      </Routes>
    </MemoryRouter></ConfirmProvider>;
  },
}));

import { Root } from "./main";

beforeEach(() => {
  vi.clearAllMocks();
  queryClient.clear();
  useConversationStore.getState().resetSession();
  useBuilderStore.getState().reset();
  localStorage.clear();
  Object.defineProperty(document, "cookie", { writable: true, value: "" });
  api.branding.mockResolvedValue({ app_title: "Acme header", primary_color: "#123456" });
  api.logout.mockResolvedValue({});
});
afterEach(() => {
  localStorage.clear();
  window.history.replaceState({}, "", "/");
});

it("forgets cached answers and conversation context before another session uses the same tab", async () => {
  const user = userEvent.setup();
  localStorage.setItem("tenant_id", "tenant");
  localStorage.setItem("user_role", "modeler");
  setSessionExpiry(3600);
  document.cookie = "csrf_token=present";
  window.history.replaceState({}, "", "/session-test");
  api.me.mockResolvedValue({ id: "first-user", role: "modeler" });
  queryClient.setQueryData(["me"], { id: "first-user", role: "modeler" });
  queryClient.setQueryData(["turns", "project", "conversation"], ["Private answer"]);
  queryClient.setQueryData(["dimensions", "project", "model"], ["Restricted field"]);
  useConversationStore.setState({
    activeConversationId: "conversation",
    pendingModelId: "model",
    pendingPersonaId: "persona",
    isStreaming: true,
  });
  useBuilderStore.getState().setPivotState({ executeResult: { rows: [[123]] } });
  useBuilderStore.getState().setGlobalMessage("Private query result");
  const mutation = queryClient.getMutationCache().build(queryClient, {
    mutationFn: async () => "Private mutation result",
  });
  await mutation.execute(undefined);
  let finishQuery!: (answer: string) => void;
  const pending = queryClient.fetchQuery({
    queryKey: ["pending-answer"],
    queryFn: () => new Promise<string>((resolve) => { finishQuery = resolve; }),
  }).catch((error) => error);

  const firstSession = render(<Root />);
  await screen.findByText("modeler Private answer");
  await user.click(screen.getByRole("button", { name: "Account menu" }));
  await user.click(screen.getByRole("menuitem", { name: "Log out" }));
  expect(screen.getByText("Public sign-in")).toBeInTheDocument();
  expect(queryClient.getQueryCache().getAll()).toEqual([]);
  expect(queryClient.getMutationCache().getAll()).toEqual([]);
  expect(useConversationStore.getState()).toMatchObject({
    activeConversationId: null, pendingModelId: null,
    pendingPersonaId: null, isStreaming: false,
  });
  expect(useBuilderStore.getState().pivotState.executeResult).toBeNull();
  expect(useBuilderStore.getState().messageHistory).toEqual([]);
  expect(localStorage.getItem("tenant_id")).toBeNull();
  expect(localStorage.getItem("user_role")).toBeNull();
  expect(localStorage.getItem("session_expires_at")).toBeNull();
  finishQuery("Late private answer");
  expect(isCancelledError(await pending)).toBe(true);
  expect(queryClient.getQueryData(["pending-answer"])).toBeUndefined();

  firstSession.unmount();
  api.me.mockResolvedValue({ id: "second-user", role: "viewer" });
  localStorage.setItem("tenant_id", "tenant");
  localStorage.setItem("user_role", "viewer");
  window.history.replaceState({}, "", "/session-test");
  render(<Root />);
  expect(screen.queryByText(/Private answer|modeler/)).not.toBeInTheDocument();
  await screen.findByText("viewer");
  expect(queryClient.getQueryData(["me"])).toEqual({ id: "second-user", role: "viewer" });
});

describe("public startup and authenticated tenant branding", () => {
  it("does not request protected branding on login for a remembered workspace", async () => {
    localStorage.setItem("tenant_id", "remembered-tenant");
    window.history.replaceState({}, "", "/login");
    render(<Root />);
    expect(screen.getByText("Public sign-in")).toBeInTheDocument();
    await act(async () => { window.dispatchEvent(new Event("tessallite:session-expired")); });
    expect(api.me).not.toHaveBeenCalled();
    expect(api.branding).not.toHaveBeenCalled();
    expect(screen.queryByText("Session Expired")).not.toBeInTheDocument();
  });

  it("loads branding only after validation and applies the same result to the theme", async () => {
    localStorage.setItem("tenant_id", "validated-tenant");
    document.cookie = "csrf_token=present";
    let accept!: (value: unknown) => void;
    api.me.mockImplementation(() => new Promise((resolve) => { accept = resolve; }));
    render(<Root />);
    expect(api.branding).not.toHaveBeenCalled();
    await act(async () => { accept({ id: "user", role: "viewer" }); });
    await waitFor(() => expect(screen.getByText("Acme header #123456")).toBeInTheDocument());
    expect(api.branding).toHaveBeenCalledExactlyOnceWith("validated-tenant");
  });
});
