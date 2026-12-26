import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const jobsMock = vi.fn();
const getDependenciesMock = vi.fn();
let readOnly = false;

vi.mock("../../api/hooks", () => ({
  useAISchedulerConfig: () => ({
    data: {
      id: "cfg-1",
      model_id: "m-1",
      ai_enabled: false,
      cron_expression: "0 5 * * *",
      lookback_hours: 168,
      max_creates_per_run: 3,
      dry_run: false,
    },
    isLoading: false,
  }),
  useAggregates: () => ({ data: [] }),
}));

vi.mock("../../api/client", () => ({
  aiSchedulerApi: { update: vi.fn() },
  aiOptimizerApi: { triggerRun: vi.fn() },
  optimizerApiClient: { runModelSweep: vi.fn() },
  schedulerApiClient: {
    jobs: (...args: unknown[]) => jobsMock(...args),
    getDependencies: (...args: unknown[]) => getDependenciesMock(...args),
    createDependency: vi.fn(),
    deleteDependency: vi.fn(),
    triggerRefresh: vi.fn(),
    triggerKpiSnapshotSweep: vi.fn(),
    triggerKpiSnapshotPurge: vi.fn(),
    triggerPocketSweep: vi.fn(),
    triggerPocketEviction: vi.fn(),
  },
}));

vi.mock("../../store/builderStore", () => ({
  useBuilderStore: (selector: (state: { readOnly: boolean }) => unknown) =>
    selector({ readOnly }),
}));

vi.mock("../Settings/SLAConfigPanel", () => ({
  SLAConfigPanel: () => null,
}));

vi.mock("../../i18n", () => ({ useT: () => (key: string) => key }));

import SchedulerPanel from "./SchedulerPanel";

beforeEach(() => {
  vi.clearAllMocks();
  readOnly = false;
  getDependenciesMock.mockResolvedValue({ dependencies: [], execution_order: [] });
});

afterEach(() => {
  localStorage.removeItem("user_role");
});

describe("SchedulerPanel scheduler job ledger", () => {
  it("renders durable job outcomes and error details for a system administrator", async () => {
    localStorage.setItem("user_role", "system_admin");
    const lastFinished = "2026-08-22T14:05:00Z";
    const nextRun = "2026-08-23T05:00:00Z";
    const job = {
      job_id: "daily_query_log_purge_sweep",
      name: "Query log purge",
      next_run_time: nextRun,
      last_status: "error",
      last_run_at: "2026-08-22T14:00:00Z",
      last_finished_at: lastFinished,
      last_outcome: "0 tenants completed",
      last_error: "source unavailable",
      last_trigger_source: "scheduled",
    };
    jobsMock.mockResolvedValue({
      jobs: [
        { ...job, job_id: "z-retirement", name: "Retirement" },
        ...Array.from({ length: 19 }, (_, index) => ({
          ...job, job_id: `fixture-${index}`, name: `Fixture ${index}`,
          last_error: null, last_status: null, last_finished_at: null,
          last_trigger_source: null, next_run_time: null,
        })),
        job,
      ],
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <SchedulerPanel projectId="p-1" modelId="m-1" tenantId="acme" />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Query log purge")).toBeInTheDocument();
    expect(screen.getByText("scheduler.jobLedgerStatusError")).toBeInTheDocument();
    expect(screen.getByText(new Date(lastFinished).toLocaleString())).toBeInTheDocument();
    expect(screen.getByText("source unavailable")).toBeInTheDocument();
    expect(screen.getByText(new Date(nextRun).toLocaleString())).toBeInTheDocument();
    expect(screen.getByText("scheduler.jobLedgerTriggerScheduled")).toBeInTheDocument();
    expect(jobsMock).toHaveBeenCalledTimes(1);
    expect(jobsMock).toHaveBeenCalledWith("p-1", "m-1");

    fireEvent.click(screen.getByRole("button", { name: "Go to next page" }));
    expect(await screen.findByText("Retirement")).toBeInTheDocument();
    expect(screen.queryByText("Query log purge")).not.toBeInTheDocument();
    expect(jobsMock).toHaveBeenCalledTimes(1);
  });

  it("does not request or display platform job details for a read-only modeller view", () => {
    localStorage.setItem("user_role", "modeler");
    readOnly = true;
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <SchedulerPanel projectId="p-1" modelId="m-1" tenantId="acme" />
      </QueryClientProvider>,
    );

    expect(screen.queryByText("scheduler.jobLedgerTitle")).not.toBeInTheDocument();
    expect(jobsMock).not.toHaveBeenCalled();
  });
});
