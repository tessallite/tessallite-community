import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import AccountMenuButton from "./AccountMenuButton";
import UnsavedChangesGuard from "./Builder/UnsavedChangesGuard";
import { ConfirmProvider } from "./Confirm";
import { queryClient } from "../api/queryClient";
import { setSessionExpiry } from "../api/auth";
import { useBuilderStore } from "../store/builderStore";
import { useModelEditorStore } from "../store/useModelEditorStore";

const { logout, logoutAll, me, changePassword } = vi.hoisted(() => ({ logout: vi.fn(), logoutAll: vi.fn(), me: vi.fn(), changePassword: vi.fn() }));
vi.mock("../api/client", () => ({ authApi: { logout, logoutAll, me, changePassword } }));

beforeEach(() => {
  logout.mockReset().mockResolvedValue({});
  logoutAll.mockReset().mockResolvedValue({});
  localStorage.setItem("tenant_id", "tenant");
  setSessionExpiry(3600);
  useModelEditorStore.getState().setModel({
    modelId: "model", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null,
  });
  useModelEditorStore.getState().markDirty();
  useBuilderStore.getState().setWorkingSelection("project", "model", { personaId: "persona" });
  useBuilderStore.getState().setPendingSql("SELECT revenue FROM model");
  useBuilderStore.getState().setPivotState({ executeResult: { rows: [[123]] } });
  queryClient.setQueryData(["model"], { id: "model", name: "Working model" });
});

afterEach(() => {
  cleanup();
  useModelEditorStore.getState().clearModel();
  useBuilderStore.getState().reset();
  queryClient.clear();
  localStorage.clear();
});

it.each([false, true])("preserves unsaved work until logout confirmation resolves to %s", async (proceed) => {
  const user = userEvent.setup();
  const router = createMemoryRouter([
    { path: "/builder", element: <><UnsavedChangesGuard /><AccountMenuButton /></> },
    { path: "/login", element: <div>Public sign-in</div> },
  ], { initialEntries: ["/builder"] });
  render(<ConfirmProvider><RouterProvider router={router} /></ConfirmProvider>);
  const before = useBuilderStore.getState();
  await user.click(screen.getByRole("button", { name: "Account menu" }));
  await user.click(screen.getByRole("menuitem", { name: "Log out" }));
  await screen.findByRole("dialog");
  expect(logout).not.toHaveBeenCalled();
  expect(localStorage.getItem("tenant_id")).toBe("tenant");
  expect(useBuilderStore.getState()).toBe(before);
  expect(router.state.location.state?.signedOutEverywhere).toBeUndefined();
  expect(queryClient.getQueryData(["model"])).toEqual({ id: "model", name: "Working model" });

  await user.click(screen.getByRole("button", { name: proceed ? "Continue" : "Cancel" }));
  if (proceed) {
    await screen.findByText("Public sign-in");
    await waitFor(() => expect(logout).toHaveBeenCalledOnce());
    expect(queryClient.getQueryCache().getAll()).toEqual([]);
    expect(useBuilderStore.getState()).toMatchObject({
      workingSelections: {}, pendingSql: null, pivotState: { executeResult: null },
    });
    expect(useModelEditorStore.getState()).toMatchObject({ modelId: null, isDirty: false });
    expect(localStorage.getItem("tenant_id")).toBeNull();
  } else {
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(router.state.location.pathname).toBe("/builder");
    expect(useBuilderStore.getState()).toBe(before);
    expect(useModelEditorStore.getState().isDirty).toBe(true);
    expect(localStorage.getItem("tenant_id")).toBe("tenant");
    expect(logout).not.toHaveBeenCalled();
    // The ordinary navigation guard still protects the retained edits.
    act(() => { void router.navigate("/login"); });
    await screen.findByRole("dialog");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(router.state.location.pathname).toBe("/builder");
  }
  router.dispose();
});

function renderMenu() {
  const router = createMemoryRouter([
    { path: "/builder", element: <><UnsavedChangesGuard /><AccountMenuButton /></> },
    { path: "/login", element: <div>Public sign-in</div> },
  ], { initialEntries: ["/builder"] });
  render(<ConfirmProvider><RouterProvider router={router} /></ConfirmProvider>);
  return router;
}

async function signOutEverywhere(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Account menu" }));
  await user.click(screen.getByRole("menuitem", { name: "Sign out everywhere" }));
  await user.click(await screen.findByRole("button", { name: "Continue" }));
}

it("signs out everywhere only once the server confirms it, showing it as pending meanwhile", async () => {
  const user = userEvent.setup();
  const answer = Promise.withResolvers<unknown>();
  logoutAll.mockReturnValue(answer.promise);
  const router = renderMenu();
  await signOutEverywhere(user);

  expect(await screen.findByText("Signing out of every session…")).toBeInTheDocument();
  expect(router.state.location.pathname).toBe("/builder");
  expect(localStorage.getItem("tenant_id")).toBe("tenant");

  await act(async () => answer.resolve({}));
  await screen.findByText("Public sign-in");
  expect(router.state.location.state).toEqual({ signedOutEverywhere: true });
  expect(localStorage.getItem("tenant_id")).toBeNull();
  expect(queryClient.getQueryCache().getAll()).toEqual([]);
  expect(logout).not.toHaveBeenCalled();
  router.dispose();
});

it.each([new Error("Network Error"), { response: { status: 401 } }])(
  "keeps the failure visible until sign-out everywhere is retried (%#)", async (failure) => {
    const user = userEvent.setup();
    logoutAll.mockRejectedValueOnce(failure);
    const router = renderMenu();
    await signOutEverywhere(user);

    expect(await screen.findByText(/Sign out everywhere did not complete/)).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/builder");
    expect(localStorage.getItem("tenant_id")).toBe("tenant");
    expect(router.state.location.state?.signedOutEverywhere).toBeUndefined();
    expect(queryClient.getQueryData(["model"])).toEqual({ id: "model", name: "Working model" });

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await signOutEverywhere(user);
    await screen.findByText("Public sign-in");
    expect(logoutAll).toHaveBeenCalledTimes(2);
    expect(router.state.location.state).toEqual({ signedOutEverywhere: true });
    router.dispose();
  },
);

it("keeps the local session on a wrong password and returns to login after a successful change", async () => {
  useModelEditorStore.getState().clearModel();
  me.mockResolvedValue({ auth_source: "local" });
  changePassword.mockRejectedValueOnce({
    isAxiosError: true, response: { status: 400, data: { detail: "incorrect_current_password" } },
  }).mockResolvedValueOnce({});
  const user = userEvent.setup();
  const router = createMemoryRouter([
    { path: "/", element: <AccountMenuButton /> },
    { path: "/login", element: <div>Public sign-in</div> },
  ]);
  render(<ConfirmProvider><RouterProvider router={router} /></ConfirmProvider>);
  await user.click(screen.getByRole("button", { name: "Account menu" }));
  await user.click(screen.getByRole("menuitem", { name: "Change password" }));
  const current = await screen.findByLabelText(/^Current password/);
  await user.type(current, "incorrect");
  await user.type(screen.getByLabelText(/^New password/), "NewPassword123");
  const submit = screen.getByRole("button", { name: "Change password" });
  expect(submit).toBeDisabled();
  await user.type(screen.getByLabelText(/^Confirm new password/), "NewPassword123");
  await user.click(submit);
  await screen.findByText(/current password is incorrect/i);
  expect(localStorage.getItem("tenant_id")).toBe("tenant");
  await user.clear(current);
  await user.type(current, "previous");
  await user.click(submit);
  await screen.findByText("Public sign-in");
  expect(changePassword).toHaveBeenLastCalledWith("previous", "NewPassword123");
  expect(localStorage.getItem("tenant_id")).toBeNull();
  router.dispose();
});
