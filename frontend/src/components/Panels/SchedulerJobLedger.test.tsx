import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const state = vi.hoisted(() => ({ systemAdmin: false }));

vi.mock("../../auth/currentUser", () => ({ isSystemAdmin: () => state.systemAdmin }));
vi.mock("../../i18n", () => ({ useT: () => (key: string) => key }));
vi.mock("../../api/client", () => ({ schedulerApiClient: { jobs: vi.fn() } }));
vi.mock("@tanstack/react-query", () => ({
  useQuery: () => ({
    isLoading: false,
    isError: false,
    data: { jobs: [{
      job_id: "refresh", name: "Refresh", last_status: "error",
      last_finished_at: null, last_error: "private failure detail",
      next_run_time: null, last_trigger_source: "manual",
    }] },
  }),
}));

import { SchedulerJobLedger } from "./SchedulerJobLedger";

beforeEach(() => { state.systemAdmin = false; });

describe("scheduler job diagnostics", () => {
  it("hides error details for a non-system administrator", () => {
    render(<SchedulerJobLedger projectId="project" modelId="model" />);
    expect(screen.queryByText("scheduler.jobLedgerError")).not.toBeInTheDocument();
    expect(screen.queryByText("private failure detail")).not.toBeInTheDocument();
    expect(screen.getByText("scheduler.jobLedgerStatusError")).toBeInTheDocument();
  });

  it("shows error details to a system administrator", () => {
    state.systemAdmin = true;
    render(<SchedulerJobLedger projectId="project" modelId="model" />);
    expect(screen.getByText("scheduler.jobLedgerError")).toBeInTheDocument();
    expect(screen.getByText("private failure detail")).toBeInTheDocument();
  });
});
