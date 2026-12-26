/**
 * Bug-8785: the aggregate refresh editor must never overwrite a persisted
 * policy the user did not edit.
 *
 * The editor seeded every row from a local daily/full/blank default and then
 * POSTed EVERY active aggregate on save. `aggregatesApi.getPolicy` was never
 * called, so an aggregate carrying a persisted incremental/append-only policy
 * displayed as "full" and was cleared the moment the user saved an unrelated
 * change on a different row.
 *
 * Guard: these tests. Tier: T1.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import en from "../../i18n";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const getPolicyMock = vi.fn();
const getIncrementalOptionsMock = vi.fn();
const setPolicyMock = vi.fn();
const useAggregatesMock = vi.fn();

vi.mock("../../api/client", () => ({
  aggregatesApi: {
    getIncrementalOptions: (...a: unknown[]) => getIncrementalOptionsMock(...a),
    getPolicy: (...a: unknown[]) => getPolicyMock(...a),
    setPolicy: (...a: unknown[]) => setPolicyMock(...a),
  },
}));

vi.mock("../../api/hooks", () => ({
  useAggregates: (...a: unknown[]) => useAggregatesMock(...a),
}));

import { RefreshTab } from "./AggregatesPanel";

const INCREMENTAL_AGG = "agg-incremental";
const OTHER_AGG = "agg-other";

function persistedIncrementalPolicy(overrides: Record<string, unknown> = {}) {
  return {
    id: "p1",
    aggregate_definition_id: INCREMENTAL_AGG,
    refresh_mode: "incremental",
    cron_expression: "0 3 * * *",
    incremental_column: "business_date",
    incremental_column_id: "col-bd",
    incremental_lookback: 7,
    incremental_append_only: true,
    full_rebuild_interval_days: 30,
    is_enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function renderTab(canEdit = true) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  render(
    <QueryClientProvider client={qc}>
      <RefreshTab projectId="p" modelId="m" canEdit={canEdit} />
    </QueryClientProvider>,
  );
  return qc;
}

beforeEach(() => {
  vi.clearAllMocks();
  useAggregatesMock.mockReturnValue({
    data: [
      { id: INCREMENTAL_AGG, status: "fresh", physical_table_name: "agg_inc" },
      { id: OTHER_AGG, status: "fresh", physical_table_name: "agg_other" },
    ],
    isLoading: false,
  });
  getPolicyMock.mockImplementation(async (_p: string, _m: string, aggId: string) => {
    if (aggId === INCREMENTAL_AGG) return persistedIncrementalPolicy();
    throw { isAxiosError: true, response: { status: 404 } };
  });
  getIncrementalOptionsMock.mockImplementation(async (_p, _m, aggId) => aggId === INCREMENTAL_AGG
    ? { columns: [{ id: "col-bd", name: "business_date", label: "fact_sales.business_date" }], selected_column_id: "col-bd" }
    : { columns: [], unavailable_reason: "grain", selected_column_id: null });
  setPolicyMock.mockResolvedValue({});
});

describe("Bug-8785 refresh policy hydration", () => {
  it("reads the persisted policy for every active aggregate", async () => {
    renderTab();
    await waitFor(() => expect(getPolicyMock).toHaveBeenCalledWith("p", "m", INCREMENTAL_AGG));
    expect(getPolicyMock).toHaveBeenCalledWith("p", "m", OTHER_AGG);
  });

  it("shows a reader the saved watermark name without the author-only eligibility list", async () => {
    getPolicyMock.mockImplementation(async (_p: string, _m: string, aggId: string) => {
      if (aggId === INCREMENTAL_AGG) return persistedIncrementalPolicy({ incremental_column_id: null });
      throw { isAxiosError: true, response: { status: 404 } };
    });
    renderTab(false);
    const row = within(await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`));
    expect(row.getByRole("textbox", { name: en["rebuildMethod.dateColumnLabel"] })).toHaveValue("business_date");
    expect(row.queryByText(en["rebuildMethod.chooseEligibleColumn"])).not.toBeInTheDocument();
    expect(getIncrementalOptionsMock).not.toHaveBeenCalled();
    expect(screen.getByTestId("refresh-save-all")).toBeDisabled();
    expect(setPolicyMock).not.toHaveBeenCalled();
  });

  it("keeps a withdrawn append-only declaration when only the frequency changes", async () => {
    getPolicyMock.mockImplementation(async (_p: string, _m: string, aggId: string) => {
      if (aggId === INCREMENTAL_AGG) return persistedIncrementalPolicy({ incremental_append_only: false });
      throw { isAxiosError: true, response: { status: 404 } };
    });
    renderTab();
    const row = within(await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`));
    const user = userEvent.setup();
    expect(row.getByTestId("incremental-suspended-notice")).toHaveTextContent(en["rebuildMethod.incrementalSuspended"]);
    expect(row.queryByTestId("append-only-contract-notice")).not.toBeInTheDocument();
    await user.click(row.getByRole("combobox", { name: "Rebuild frequency" }));
    await user.click(screen.getByRole("option", { name: en["frequency.daily2am"] }));
    await user.click(screen.getByTestId("refresh-save-all"));
    await waitFor(() => expect(setPolicyMock).toHaveBeenCalledExactlyOnceWith(
      "p", "m", INCREMENTAL_AGG, expect.objectContaining({
        cron_expression: "0 2 * * *",
        refresh_mode: "incremental",
        incremental_append_only: false,
      }),
    ));
  });

  it("restores the append-only declaration only when the modeller resumes Only new rows", async () => {
    getPolicyMock.mockImplementation(async (_p: string, _m: string, aggId: string) => {
      if (aggId === INCREMENTAL_AGG) return persistedIncrementalPolicy({ incremental_append_only: false });
      throw { isAxiosError: true, response: { status: 404 } };
    });
    renderTab();
    const row = within(await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`));
    const user = userEvent.setup();
    await user.click(row.getByRole("button", { name: en["rebuildMethod.resumeIncremental"] }));
    expect(row.getByTestId("append-only-contract-notice")).toBeVisible();
    await user.click(screen.getByTestId("refresh-save-all"));
    await waitFor(() => expect(setPolicyMock).toHaveBeenCalledExactlyOnceWith(
      "p", "m", INCREMENTAL_AGG, expect.objectContaining({
        refresh_mode: "incremental",
        incremental_column_id: "col-bd",
        incremental_append_only: true,
      }),
    ));
  });

  it("reloads a policy suspended during save and lets the modeller reapply the frequency", async () => {
    let policy = persistedIncrementalPolicy({ updated_at: "2026-01-01T00:00:00.123456Z" });
    const loaded = policy;
    let reloadUnavailable = false;
    getPolicyMock.mockImplementation(async (_p: string, _m: string, aggId: string) => {
      if (aggId !== INCREMENTAL_AGG) throw { isAxiosError: true, response: { status: 404 } };
      if (reloadUnavailable) throw new Error("Refresh policy temporarily unavailable");
      return policy;
    });
    setPolicyMock.mockImplementationOnce(async () => {
      policy = persistedIncrementalPolicy({
        incremental_append_only: false, updated_at: "2026-01-01T00:00:00.654321Z",
      });
      reloadUnavailable = true;
      throw { isAxiosError: true, response: { status: 409 } };
    });
    renderTab();
    const row = within(await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`));
    const user = userEvent.setup();
    await user.click(row.getByRole("combobox", { name: "Rebuild frequency" }));
    await user.click(screen.getByRole("option", { name: en["frequency.daily2am"] }));
    await user.click(screen.getByTestId("refresh-save-all"));

    const retry = await screen.findByRole("button", { name: en["common.retry"] });
    expect(screen.getByText(/review the current settings and reapply/i)).toBeVisible();
    expect(setPolicyMock).toHaveBeenCalledExactlyOnceWith(
      "p", "m", INCREMENTAL_AGG, expect.objectContaining({
        expected_policy: { id: loaded.id, updated_at: loaded.updated_at, incremental_append_only: true },
        cron_expression: "0 2 * * *",
      }),
    );

    reloadUnavailable = false;
    await user.click(retry);
    const reloadedRow = within(await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`));
    expect(reloadedRow.getByTestId("incremental-suspended-notice")).toBeVisible();
    const save = screen.getByTestId("refresh-save-all");
    expect(save).toBeDisabled();
    await user.click(reloadedRow.getByRole("combobox", { name: "Rebuild frequency" }));
    await user.click(screen.getByRole("option", { name: en["frequency.daily2am"] }));
    await user.click(save);
    expect(setPolicyMock).toHaveBeenNthCalledWith(
      2, "p", "m", INCREMENTAL_AGG, expect.objectContaining({
        expected_policy: { id: policy.id, updated_at: policy.updated_at, incremental_append_only: false },
        incremental_append_only: false,
        cron_expression: "0 2 * * *",
      }),
    );
  });

  it("keeps a draft resume tied to the policy the modeller reviewed", async () => {
    const loaded = persistedIncrementalPolicy({ incremental_append_only: false });
    let policy = loaded;
    getPolicyMock.mockImplementation(async (_p: string, _m: string, aggId: string) => {
      if (aggId === INCREMENTAL_AGG) return policy;
      throw { isAxiosError: true, response: { status: 404 } };
    });
    setPolicyMock.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409 } });
    const qc = renderTab();
    const row = within(await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`));
    const user = userEvent.setup();
    await user.click(row.getByRole("button", { name: en["rebuildMethod.resumeIncremental"] }));
    policy = persistedIncrementalPolicy({
      incremental_append_only: false, updated_at: "2026-01-01T00:00:01Z",
    });
    await act(async () => {
      await qc.invalidateQueries({ queryKey: ["aggregate-refresh-policies"] });
    });
    const save = screen.getByTestId("refresh-save-all");
    await user.click(save);
    expect(await screen.findByText(/review the current settings and reapply/i)).toBeVisible();
    expect(await row.findByRole("button", { name: en["rebuildMethod.resumeIncremental"] })).toBeEnabled();
    expect(save).toBeDisabled();
    expect(setPolicyMock).toHaveBeenCalledExactlyOnceWith(
      "p", "m", INCREMENTAL_AGG, expect.objectContaining({
        expected_policy: { id: loaded.id, updated_at: loaded.updated_at, incremental_append_only: false },
        incremental_append_only: true,
      }),
    );
  });

  it("saves nothing when the user edited nothing", async () => {
    renderTab();
    await waitFor(() => expect(getPolicyMock).toHaveBeenCalled());

    const save = await screen.findByTestId("refresh-save-all");
    // With no edits there is nothing to persist, so the control is inert.
    expect(save).toBeDisabled();
    expect(setPolicyMock).not.toHaveBeenCalled();
  });

  it("saves only the edited schedule and explains why incremental is unavailable", async () => {
    renderTab();
    const row = within(await screen.findByTestId(`refresh-schedule-${OTHER_AGG}`));
    const user = userEvent.setup();
    expect(row.getByText(/requires an untransformed timestamp/)).toBeInTheDocument();
    await user.click(row.getByRole("combobox", { name: "Rebuild method" }));
    expect(screen.queryByRole("option", { name: /Only new rows/ })).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    await user.click(row.getByRole("combobox", { name: "Rebuild frequency" }));
    await user.click(screen.getByRole("option", { name: en["frequency.daily2am"] }));
    await user.click(screen.getByTestId("refresh-save-all"));
    await waitFor(() => expect(setPolicyMock).toHaveBeenCalledExactlyOnceWith(
      "p", "m", OTHER_AGG, expect.objectContaining({
        cron_expression: "0 2 * * *", refresh_mode: "scheduled", expected_policy: null,
      }),
    ));
  });

  it("keeps a custom cron and eligible watermark when changing the lookback", async () => {
    renderTab();
    await waitFor(() => expect(getPolicyMock).toHaveBeenCalled());

    const row = await screen.findByTestId(`refresh-schedule-${INCREMENTAL_AGG}`);
    const user = userEvent.setup();
    const lookback = row.querySelector("input[type='number']");
    if (lookback) {
      await user.clear(lookback);
      await user.type(lookback, "8");
    }

    const save = await screen.findByTestId("refresh-save-all");
    if (!(save as HTMLButtonElement).disabled) await user.click(save);

    await waitFor(() => expect(setPolicyMock).toHaveBeenCalled());
    const call = setPolicyMock.mock.calls.find((c) => c[2] === INCREMENTAL_AGG);
    expect(call, "the edited aggregate must be the one written").toBeTruthy();
    // The persisted incremental authority survives a save of that row.
    expect(call![3].refresh_mode).toBe("incremental");
    expect(call![3].incremental_append_only).toBe(true);
    // Bug-10651: the persisted column identity survives too.
    expect(call![3].incremental_column_id).toBe("col-bd");
    expect(call![3].cron_expression).toBe("0 3 * * *");
    expect(call![3].incremental_lookback).toBe(8);
  });
});
