import { beforeEach, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext, loadLocale } from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";
import SchedulerPanel from "./SchedulerPanel";

const refreshAll = vi.fn();
const modelJobs = vi.hoisted(() => ({
  triggerKpiSnapshotSweep: vi.fn(), triggerKpiSnapshotPurge: vi.fn(),
  triggerPocketSweep: vi.fn(), triggerPocketEviction: vi.fn(),
}));
const { triggerKpiSnapshotSweep, triggerKpiSnapshotPurge, triggerPocketSweep, triggerPocketEviction } = modelJobs;
const statuses = ["fresh", "stale", "invalidating", "failed", "pending", "retired", "disabled", "invalid"];
const aggregates = statuses.map(status => ({ id: status, status, physical_table_name: `agg_${status}` }));
// Bug-11572: "invalid" is rebuildable; a full rebuild re-validates it.
const eligible = ["fresh", "stale", "invalidating", "failed", "pending", "invalid"];
const config = { ai_enabled: false, cron_expression: "0 5 * * *", lookback_hours: 168,
  max_creates_per_run: 3, dry_run: false };
vi.mock("../../api/hooks", () => ({
  useAISchedulerConfig: () => ({ data: config, isLoading: false }),
  useAggregates: () => ({ data: aggregates }),
}));
vi.mock("../../api/client", () => ({
  aiSchedulerApi: {}, aiOptimizerApi: {}, optimizerApiClient: {},
  schedulerApiClient: {
    refreshAll: (...args: unknown[]) => refreshAll(...args),
    getDependencies: vi.fn().mockResolvedValue({ dependencies: [], execution_order: [] }),
    ...modelJobs,
  },
}));
vi.mock("../Settings/SLAConfigPanel", () => ({ SLAConfigPanel: () => null }));
vi.mock("./SchedulerJobLedger", () => ({ SchedulerJobLedger: () => null }));

beforeEach(() => {
  useBuilderStore.getState().reset();
  refreshAll.mockReset().mockResolvedValue({ rebuilt: 4, failures: [{ blocked: false }, { blocked: true }] });
  triggerKpiSnapshotSweep.mockReset().mockResolvedValue({ snapshots_written: 0, latest_suppressed: 0 });
  triggerKpiSnapshotPurge.mockReset().mockResolvedValue({ purged: 0 });
  triggerPocketSweep.mockReset().mockResolvedValue({ refreshed: 0, failed: 0 });
  triggerPocketEviction.mockReset().mockResolvedValue({ evicted: 0 });
});

it("starts one model batch and reports failed and blocked refreshes", async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={qc}><SchedulerPanel projectId="p1" modelId="m1" tenantId="t1" /></QueryClientProvider>);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Rebuild all" }));
  await waitFor(() => expect(refreshAll).toHaveBeenCalledExactlyOnceWith("p1", "m1"));
  expect(await screen.findByText("Refresh complete: 4 succeeded, 1 failed, 1 blocked.")).toBeInTheDocument();
  // Bug-14244: every run button of a model's panel runs only that model's jobs.
  for (const name of ["Run snapshot sweep now", "Purge old snapshots", "Run pocket refresh now", "Evict unused pockets"]) {
    await user.click(screen.getByRole("button", { name }));
  }
  for (const trigger of Object.values(modelJobs)) {
    await waitFor(() => expect(trigger).toHaveBeenCalledExactlyOnceWith("m1"));
  }
  // The dependency editor shares the same supported eligibility owner.
  const combos = screen.getAllByRole("combobox");
  await user.click(combos[combos.length - 2]);
  const options = within(await screen.findByRole("listbox")).getAllByRole("option");
  expect(options.map(option => option.textContent)).toEqual(eligible.map(status => `agg_${status}`));
});

it("formats singular and independent plural counts for snapshot and pocket operations", async () => {
  triggerKpiSnapshotSweep
    .mockResolvedValueOnce({ status: "completed", snapshots_written: 1, models_failed: 0, latest_suppressed: 0 })
    .mockResolvedValueOnce({ status: "partial", snapshots_written: 1, models_failed: 1, latest_suppressed: 0 })
    .mockResolvedValueOnce({ status: "partial", snapshots_written: 1, models_failed: 2, latest_suppressed: 0 })
    .mockResolvedValueOnce({ status: "partial", snapshots_written: 3, models_failed: 1, latest_suppressed: 0 });
  triggerKpiSnapshotPurge.mockResolvedValueOnce({ purged: 1 });
  triggerPocketSweep.mockResolvedValueOnce({ refreshed: 1, failed: 0 })
    .mockResolvedValueOnce({ refreshed: 1, failed: 2 })
    .mockResolvedValueOnce({ refreshed: 0, failed: 1 });
  triggerPocketEviction.mockResolvedValueOnce({ evicted: 1 });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={qc}><SchedulerPanel projectId="p1" modelId="m1" tenantId="t1" /></QueryClientProvider>);
  const user = userEvent.setup();

  const snapshotBtn = screen.getByRole("button", { name: "Run snapshot sweep now" });
  await user.click(snapshotBtn);
  expect(await screen.findByText("KPI snapshot sweep completed. 1 snapshot written.")).toBeInTheDocument();

  await user.click(snapshotBtn);
  expect(await screen.findByText("KPI snapshot sweep partly succeeded: 1 snapshot written, 1 model failed. Check the scheduler logs.")).toBeInTheDocument();

  await user.click(snapshotBtn);
  expect(await screen.findByText("KPI snapshot sweep partly succeeded: 1 snapshot written, 2 models failed. Check the scheduler logs.")).toBeInTheDocument();

  await user.click(snapshotBtn);
  expect(await screen.findByText("KPI snapshot sweep partly succeeded: 3 snapshots written, 1 model failed. Check the scheduler logs.")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Purge old snapshots" }));
  expect(await screen.findByText("Purged 1 old snapshot.")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Run pocket refresh now" }));
  expect(await screen.findByText("Pocket sweep completed. 1 pocket refreshed.")).toBeInTheDocument();
  // Bug-18150, Bug-19269: a failed refresh is not reported as success.
  for (const [text, severity] of [
    ["Pocket sweep: 1 pocket refreshed, 2 pockets failed. Check the scheduler logs.", "warning"],
    ["Pocket sweep: 0 pockets refreshed, 1 pocket failed. Check the scheduler logs.", "error"],
  ]) {
    await user.click(screen.getByRole("button", { name: "Run pocket refresh now" }));
    expect((await screen.findByText(text)).closest(".MuiAlert-root")?.className).toMatch(new RegExp(severity, "i"));
  }

  await user.click(screen.getByRole("button", { name: "Evict unused pockets" }));
  expect(await screen.findByText("Evicted 1 unused pocket table.")).toBeInTheDocument();
});

it("preserves localized partial snapshot sweep feedback with independent counts", async () => {
  const deMessages = await loadLocale("de");
  triggerKpiSnapshotSweep.mockResolvedValueOnce({
    status: "partial",
    snapshots_written: 1,
    models_failed: 2,
    latest_suppressed: 0,
  });

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={deMessages}>
        <SchedulerPanel projectId="p1" modelId="m1" tenantId="t1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: deMessages["scheduler.kpiSnapshotSweepButton"] }));
  const notice = await screen.findByText(
    "KPI-Snapshot-Sweep teilweise erfolgreich: 1 Snapshot geschrieben, 2 Modelle fehlgeschlagen. Prüfen Sie die Scheduler-Logs.",
  );
  expect(notice).toBeInTheDocument();
  expect(notice.textContent).not.toContain("{{");
});

it("explains a single protected KPI value alongside multiple written snapshots in French", async () => {
  triggerKpiSnapshotSweep.mockResolvedValueOnce({
    status: "completed", snapshots_written: 2, models_failed: 0, latest_suppressed: 1,
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={await loadLocale("fr")}>
        <SchedulerPanel projectId="p1" modelId="m1" tenantId="t1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "Exécuter le balayage d'instantanés maintenant" }));
  expect(await screen.findByText(/2 instantanés écrits ; 1 non écrasé car une valeur KPI plus récente était déjà publiée/)).toBeVisible();
});
