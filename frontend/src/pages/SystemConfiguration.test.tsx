import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import api, { runtimeWorkareaApi } from "../api/client";
import type { SystemSettingItem } from "../api/client";
import SystemConfiguration from "./SystemConfiguration";
import settingsResponse from "./systemCacheSettings.fixture.json";

it("lets an administrator find and save cache limits in Ceilings after resolving refreshed values", async () => {
  const previousRole = localStorage.getItem("user_role");
  const originalAdapter = api.defaults.adapter;
  const writes: { key: string; value: unknown }[] = [];
  const settingsPath = "/api/v1/system/settings";
  let nextRead: Promise<void> | undefined;
  let settingsReads = 0;
  let lastReadSignal: { readonly aborted: boolean } | undefined;
  const items: SystemSettingItem[] = settingsResponse.items.map((item) => ({ ...item }));
  const batch = {
    ...items[0], key: "optimizer.glossary_batch_size", ui_group: "AI limits",
    label: "Glossary batch size", value: 11, default: 25,
  };
  items.push(batch);
  // A group no tab names is listed under General (Bug-14025).
  const pocketRows = {
    ...items[0], key: "pocket.max_rows", ui_group: "Pocket tables",
    label: "Pocket row limit", value: 5000, default: 5000,
  };
  const budget = { key: "result.cache_max_bytes", value: 134_217_728 };
  const savedBudget = items.find(({ key }) => key === budget.key)!;
  const workarea = vi.spyOn(runtimeWorkareaApi, "status").mockResolvedValue({
    max_bytes: 1000, reserved_bytes: 0,
    max_live_entries: 10, reserved_entries: 0,
    max_concurrent_builds: 2, active_builds: 0,
    operand_max_rows: 100, operand_max_bytes: 100,
    request_max_rows: 200, request_max_bytes: 200,
    updated_at: null,
    states: {
      BUILDING: { count: 0, oldest_age_seconds: null },
      PUBLISHED: { count: 0, oldest_age_seconds: null },
      EVICTING: { count: 0, oldest_age_seconds: null },
      RETIRED: { count: 0, oldest_age_seconds: null },
    },
    stuck_builds: 0,
    published_reuse_enabled: false,
    reuse_window_seconds: 900,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  localStorage.setItem("user_role", "system_admin");
  api.defaults.adapter = async (config) => {
    const { method, url } = config;
    const success = { config, status: 200, statusText: "OK", headers: {} };
    if (method === "get" && url === settingsPath) {
      settingsReads += 1;
      lastReadSignal = config.signal;
      const snapshot = items.map((item) => ({ ...item }));
      const pendingRead = nextRead;
      nextRead = undefined;
      await pendingRead;
      return { ...success, data: { items: snapshot } };
    }
    if (method === "get" && url === `${settingsPath}/bootstrap`) {
      return { ...success, data: [] };
    }
    if (method === "get" && url === `${settingsPath}/restart-pending`) {
      const pending = items.filter((item) => item.restart_required && writes.some(({ key }) => key === item.key));
      return {
        ...success,
        data: pending.map(({ key }) => ({ setting_key: key, written_at: null, written_by: null, services: ["query-router"] })),
      };
    }
    if (method === "put" && url?.startsWith(`${settingsPath}/`)) {
      const key = decodeURIComponent(url.slice(settingsPath.length + 1));
      const item = items.find((setting) => setting.key === key);
      if (item) {
        const { value } = JSON.parse(config.data);
        writes.push({ key, value });
        item.value = value;
        return { ...success, data: { status: "ok", key, restart_required: item.restart_required } };
      }
    }
    throw new Error(`Unexpected request: ${method} ${url}`);
  };

  function openPage() {
    return render(
      <QueryClientProvider client={client}>
        <SystemConfiguration />
      </QueryClientProvider>,
    );
  }

  function deferRead() {
    let finishRead!: () => void;
    nextRead = new Promise((resolve) => { finishRead = resolve; });
    return finishRead;
  }

  try {
    const finishPreviousRead = deferRead();
    const previousPage = openPage();
    await waitFor(() => expect(settingsReads).toBe(1));
    const previousSignal = lastReadSignal;
    previousPage.unmount();
    expect(previousSignal?.aborted).toBe(true);

    savedBudget.value = 167_772_160;
    const finishOpeningRead = deferRead();
    openPage();
    await waitFor(() => expect(settingsReads).toBe(2));
    expect(screen.queryByRole("tab", { name: /^Ceilings/ })).not.toBeInTheDocument();

    await act(async () => finishPreviousRead());
    expect(screen.queryByRole("tab", { name: /^Ceilings/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("spinbutton")).not.toBeInTheDocument();

    await act(async () => finishOpeningRead());
    fireEvent.click(await screen.findByRole("tab", { name: /^Ceilings/ }));
    for (const item of [...settingsResponse.items, batch]) {
      expect(screen.getByText(item.label)).toBeVisible();
    }
    expect(screen.getAllByRole("spinbutton")).toHaveLength(items.length);
    expect(screen.getByDisplayValue(String(savedBudget.value))).toBeVisible();
    for (const saveButton of screen.getAllByRole("button", { name: "Save" })) {
      expect(saveButton).toBeDisabled();
    }

    const search = screen.getByPlaceholderText("Search keys…");
    function editCacheLimit(label: string, value: number) {
      fireEvent.change(search, { target: { value: label } });
      expect(screen.getByText(label)).toBeVisible();
      expect(screen.getByText("Restart required")).toBeVisible();
      const editor = screen.getByRole("spinbutton");
      expect(editor).toBeEnabled();
      fireEvent.change(editor, { target: { value: String(value) } });
      return editor;
    }
    const editor = editCacheLimit("Result cache budget", budget.value);
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeEnabled();
    savedBudget.value = 201_326_592;

    let rejectRead!: (error: Error) => void;
    nextRead = new Promise((_, reject) => { rejectRead = reject; });
    await act(async () => {
      void client.refetchQueries({ queryKey: ["system-settings"], exact: true });
      fireEvent.click(save);
    });
    await waitFor(() => expect(save).toBeDisabled());
    expect(editor).toHaveValue(budget.value);
    expect(writes).toHaveLength(0);

    await act(async () => rejectRead(new Error("Settings read failed")));
    expect(await screen.findByRole("alert")).toHaveTextContent("Settings read failed");
    expect(editor).toHaveValue(budget.value);
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(writes).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("changed to 201326592"));
    expect(editor).toHaveValue(budget.value);
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Keep my edit" }));
    expect(save).toBeEnabled();

    const finishRead = deferRead();
    fireEvent.click(save);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(budget.key));
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(writes).toEqual([budget]);

    await act(async () => finishRead());
    await waitFor(() => expect(editor).toBeEnabled());
    expect(save).toBeDisabled();

    items.push(pocketRows);
    await act(async () => { await client.refetchQueries({ queryKey: ["system-settings"], exact: true }); });
    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(screen.getByRole("tab", { name: /^General \(1\)/ }));
    expect(screen.getByText(pocketRows.label)).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: /^Ceilings/ }));

    const lifetime = { key: "query.cache_pocket_parsed_sql_ttl_seconds", value: 600 };
    editCacheLimit("Pocket parsed SQL cache lifetime", lifetime.value);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(`${lifetime.key} (query-router)`));
    expect(writes).toEqual([budget, lifetime]);
  } finally {
    cleanup();
    client.clear();
    api.defaults.adapter = originalAdapter;
    workarea.mockRestore();
    if (previousRole === null) localStorage.removeItem("user_role");
    else localStorage.setItem("user_role", previousRole);
  }
});
