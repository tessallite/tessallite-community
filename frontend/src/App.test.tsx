import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { Outlet } from "react-router-dom";
import { useBuilderStore } from "./store/builderStore";
import App from "./App";

const me = vi.hoisted(() => vi.fn());
vi.mock("./api/client", () => ({ authApi: { me } }));
vi.mock("./components/RequireAuth", () => ({ default: ({ children }: React.PropsWithChildren) => children }));
vi.mock("./components/Layout", () => ({ default: () => <><header>Workspace</header><Outlet /></> }));
vi.mock("./pages/Login", () => ({ default: () => null }));
vi.mock("./pages/SystemAdmin", () => ({ default: () => <div>Administration</div> }));
vi.mock("./pages/Explorer", () => ({ default: () => { throw new Error("internal detail"); } }));

afterEach(() => {
  localStorage.clear();
  useBuilderStore.getState().reset();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("keeps the workspace and dismissible errors available after a screen fails", async () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  me.mockResolvedValue({ role: "member" });
  render(<QueryClientProvider client={new QueryClient()}><App /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Reload" });
  expect(screen.getByText("Workspace")).toBeVisible();
  expect(screen.queryByText(/internal detail/)).toBeNull();
  vi.useFakeTimers();
  const store = useBuilderStore.getState();
  act(() => store.setGlobalMessage("Save failed", "error"));
  act(() => vi.advanceTimersByTime(10000));
  fireEvent.click(screen.getByText("Workspace"));
  // Later outcomes and warnings appear beside the open error.
  for (const [text, severity] of [["Saved", "success"], ["Read-only", "info"], ["Session expiring", "warning"]] as const) {
    act(() => store.setGlobalMessage(text, severity));
    expect(screen.getByText(text)).toBeVisible();
    expect(screen.getByText("Save failed")).toBeVisible();
  }
  act(() => store.setGlobalMessage("Refresh failed", "error"));
  expect(screen.getByText("Session expiring")).toBeVisible();
  act(() => vi.advanceTimersByTime(10000));
  expect(screen.queryByText("Session expiring")).toBeNull();
  const dismiss = (text: string) =>
    fireEvent.click(within(screen.getByText(text).closest<HTMLElement>("[role=alert]")!).getByRole("button", { name: "Close" }));
  dismiss("Save failed");
  expect(screen.getByText("Refresh failed")).toBeVisible();
  dismiss("Refresh failed");
  expect(screen.queryByText("Refresh failed")).toBeNull();

  act(() => {
    store.setGlobalMessage("Deploy failed", "error");
    store.setGlobalMessage("Deployed", "success");
    store.reset();
  });
  expect(screen.queryByText(/^Deploy/)).toBeNull();
});

it("redirects a refreshed system role without breaking the landing screen", async () => {
  localStorage.setItem("user_role", "member");
  me.mockResolvedValue({ role: "system_admin" });
  render(<QueryClientProvider client={new QueryClient()}><App /></QueryClientProvider>);
  expect(await screen.findByText("Administration")).toBeVisible();
  expect(localStorage.getItem("user_role")).toBe("system_admin");
});
