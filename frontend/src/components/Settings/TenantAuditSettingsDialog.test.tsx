import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { tenantAuditSettingsApi } from "../../api/client";
import type { SystemSettingItem } from "../../api/client";
import TenantAuditSettingsDialog from "./TenantAuditSettingsDialog";

vi.mock("../../api/client", () => ({
  tenantAuditSettingsApi: { list: vi.fn(), put: vi.fn() },
}));

const QUERY_KEY = ["tenant-audit-settings", "finance"];
const policy: SystemSettingItem = {
  key: "audit.retention_days",
  type: "int",
  section: "Audit logging",
  description: "Days to keep audit events",
  label: "Audit retention",
  default: 365,
  value: 365,
  restart_required: false,
  env_var: null,
  sensitive_display: false,
};
const retention = (value: number): SystemSettingItem[] => [{ ...policy, value }];

beforeEach(() => {
  vi.mocked(tenantAuditSettingsApi.list).mockReset();
  vi.mocked(tenantAuditSettingsApi.put).mockReset();
});

function openDialog(client: QueryClient) {
  const { unmount } = render(
    <QueryClientProvider client={client}>
      <TenantAuditSettingsDialog tenantId="finance" tenantName="Finance" onClose={vi.fn()} />
    </QueryClientProvider>,
  );
  return { ...within(screen.getByRole("dialog", { name: /for Finance/i })), unmount };
}

function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

it("shows a rejected retention change and saves a corrected value for the selected tenant", async () => {
  vi.mocked(tenantAuditSettingsApi.list)
    .mockResolvedValueOnce(retention(365))
    .mockResolvedValue(retention(730));
  vi.mocked(tenantAuditSettingsApi.put)
    .mockRejectedValueOnce({ response: { data: { detail: "Minimum retention is 30 days" } } })
    .mockResolvedValueOnce({ status: "ok", key: policy.key });

  const user = userEvent.setup();
  const dialog = openDialog(newClient());
  const field = await dialog.findByRole("spinbutton", { name: "Audit retention" });
  expect(field).toHaveValue(365);
  const save = dialog.getByRole("button", { name: "Save" });
  await user.clear(field);
  await user.type(field, "29");
  await user.click(save);
  expect(await dialog.findByText("Minimum retention is 30 days")).toBeVisible();

  await user.clear(field);
  await user.type(field, "730");
  await user.click(save);
  await waitFor(() => {
    expect(field).toBeEnabled();
    expect(save).toBeDisabled();
  });
  expect(tenantAuditSettingsApi.put).toHaveBeenLastCalledWith("finance", "audit.retention_days", 730);
  expect(field).toHaveValue(730);
  expect(dialog.queryByText("Minimum retention is 30 days")).not.toBeInTheDocument();
});

it("reopens on a new policy read while another observer still holds the previous request", async () => {
  const client = newClient();
  client.setQueryDefaults(QUERY_KEY, { staleTime: Infinity });
  client.setQueryData(QUERY_KEY, retention(365));
  const observer = new QueryObserver(client, { queryKey: QUERY_KEY, enabled: false });
  const unsubscribe = observer.subscribe(() => {});
  let savedRetention = 365;
  let finishPreviousRead!: (items: SystemSettingItem[]) => void;
  let finishOpeningRead!: (items: SystemSettingItem[]) => void;
  const previousRead = new Promise<SystemSettingItem[]>((resolve) => { finishPreviousRead = resolve; });
  const openingRead = new Promise<SystemSettingItem[]>((resolve) => { finishOpeningRead = resolve; });
  vi.mocked(tenantAuditSettingsApi.list)
    .mockReturnValueOnce(previousRead)
    .mockReturnValueOnce(openingRead)
    .mockResolvedValue(retention(90));

  try {
    const previous = openDialog(client);
    await waitFor(() => expect(tenantAuditSettingsApi.list).toHaveBeenCalledOnce());
    expect(previous.queryByRole("spinbutton")).not.toBeInTheDocument();
    const previousSignal = vi.mocked(tenantAuditSettingsApi.list).mock.calls[0][1];
    const previousPolicy = retention(savedRetention);
    previous.unmount();
    expect(previousSignal?.aborted).toBe(false);

    savedRetention = 730;
    const dialog = openDialog(client);
    await waitFor(() => expect(tenantAuditSettingsApi.list).toHaveBeenCalledTimes(2));
    expect(previousSignal?.aborted).toBe(true);
    expect(dialog.queryByRole("spinbutton")).not.toBeInTheDocument();

    await act(async () => finishPreviousRead(previousPolicy));
    expect(dialog.queryByRole("spinbutton")).not.toBeInTheDocument();

    await act(async () => finishOpeningRead(retention(savedRetention)));
    const field = await dialog.findByRole("spinbutton", { name: "Audit retention" });
    expect(field).toHaveValue(730);
    const save = dialog.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await act(() => client.refetchQueries({ queryKey: QUERY_KEY }));
    await waitFor(() => expect(field).toHaveValue(90));
    expect(save).toBeDisabled();
    expect(dialog.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.change(field, { target: { value: "91" } });
    expect(save).toBeEnabled();
    expect(tenantAuditSettingsApi.put).not.toHaveBeenCalled();
  } finally {
    unsubscribe();
  }
});

it("keeps an unsaved policy through failed and successful refreshes and saves only after resolving a conflict", async () => {
  const client = newClient();
  let rejectRead!: (error: Error) => void;
  vi.mocked(tenantAuditSettingsApi.list)
    .mockResolvedValueOnce(retention(365))
    .mockResolvedValueOnce(retention(0))
    .mockReturnValueOnce(new Promise((_, reject) => { rejectRead = reject; }))
    .mockResolvedValueOnce(retention(730))
    .mockResolvedValue(retention(500));
  vi.mocked(tenantAuditSettingsApi.put).mockResolvedValue({ status: "ok", key: policy.key });

  const user = userEvent.setup();
  const dialog = openDialog(client);
  const field = await dialog.findByRole("spinbutton", { name: "Audit retention" });
  const save = dialog.getByRole("button", { name: "Save" });

  await user.clear(field);
  await user.type(field, "400");
  await act(() => client.refetchQueries({ queryKey: QUERY_KEY }));
  expect(await dialog.findByRole("alert")).toHaveTextContent(/changed to 0 /);
  expect(field).toHaveValue(400);
  expect(save).toBeDisabled();

  await user.click(dialog.getByRole("button", { name: "Use saved value" }));
  expect(field).toHaveValue(0);
  expect(save).toBeDisabled();
  expect(dialog.queryByRole("alert")).not.toBeInTheDocument();

  await user.clear(field);
  await user.type(field, "500");
  expect(save).toBeEnabled();
  await act(async () => { void client.refetchQueries({ queryKey: QUERY_KEY }); });
  await waitFor(() => expect(save).toBeDisabled());
  expect(field).toHaveValue(500);
  fireEvent.click(save);
  expect(tenantAuditSettingsApi.put).not.toHaveBeenCalled();

  await act(async () => rejectRead(new Error("Policy read failed")));
  expect(await dialog.findByRole("alert")).toHaveTextContent("Policy read failed");
  expect(field).toHaveValue(500);
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(tenantAuditSettingsApi.put).not.toHaveBeenCalled();

  await user.click(dialog.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(dialog.getByRole("alert")).toHaveTextContent(/changed to 730 /));
  expect(field).toHaveValue(500);
  expect(save).toBeDisabled();
  expect(tenantAuditSettingsApi.put).not.toHaveBeenCalled();

  await user.click(dialog.getByRole("button", { name: "Keep my edit" }));
  expect(dialog.queryByRole("alert")).not.toBeInTheDocument();
  await user.click(save);
  await waitFor(() => {
    expect(tenantAuditSettingsApi.put).toHaveBeenCalledWith("finance", "audit.retention_days", 500);
    expect(field).toBeEnabled();
    expect(save).toBeDisabled();
  });
  expect(tenantAuditSettingsApi.put).toHaveBeenCalledOnce();
  expect(field).toHaveValue(500);
});

it("lets a reopened editor save after a previous write fails", async () => {
  const client = newClient();
  let rejectWrite!: (error: Error) => void;
  vi.mocked(tenantAuditSettingsApi.list)
    .mockResolvedValueOnce(retention(365))
    .mockResolvedValueOnce(retention(365))
    .mockResolvedValue(retention(90));
  vi.mocked(tenantAuditSettingsApi.put)
    .mockReturnValueOnce(new Promise((_, reject) => { rejectWrite = reject; }))
    .mockResolvedValueOnce({ status: "ok", key: policy.key });

  const user = userEvent.setup();
  const originalDialog = openDialog(client);
  const originalField = await originalDialog.findByRole("spinbutton", { name: "Audit retention" });
  await user.clear(originalField);
  await user.type(originalField, "30");
  await user.click(originalDialog.getByRole("button", { name: "Save" }));
  expect(tenantAuditSettingsApi.put).toHaveBeenCalledWith("finance", policy.key, 30);
  cleanup();

  const dialog = openDialog(client);
  const field = await dialog.findByRole("spinbutton", { name: "Audit retention" });
  const save = dialog.getByRole("button", { name: "Save" });
  await user.clear(field);
  await user.type(field, "90");
  expect(save).toBeDisabled();

  await act(async () => rejectWrite(new Error("Policy write failed")));
  await waitFor(() => expect(save).toBeEnabled());
  expect(field).toHaveValue(90);
  expect(tenantAuditSettingsApi.put).toHaveBeenCalledOnce();

  await user.click(save);
  await waitFor(() => {
    expect(field).toBeEnabled();
    expect(save).toBeDisabled();
  });
  expect(tenantAuditSettingsApi.put).toHaveBeenCalledTimes(2);
  expect(tenantAuditSettingsApi.put).toHaveBeenLastCalledWith("finance", policy.key, 90);
});
