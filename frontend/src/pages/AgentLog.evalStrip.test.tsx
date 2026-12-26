/**
 * The agent eval harness had no way in.
 *
 * `agentApi.runEval` and the `POST /projects/{id}/agent/eval/run` endpoint both
 * shipped, and nothing in the SPA called either — the only way to replay a
 * project's example questions and find out whether the agent had regressed was
 * to hit the API by hand. These tests hold the three things that matter about
 * the control now that it exists: it reaches the endpoint, it states the
 * regression verdict the server computes, and it is not offered to a role the
 * server would refuse (the run spends real LLM budget).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const runEvalMock = vi.fn();
const kpisMock = vi.fn();
const logMock = vi.fn();
const projectState = {
  data: { id: "p1", display_name: "Project One", caller_can_author: true } as {
    id: string;
    display_name: string;
    caller_can_author?: boolean;
  } | undefined,
};

vi.mock("../api/agentApi", () => ({
  agentApi: {
    runEval: (...a: unknown[]) => runEvalMock(...a),
    getKpis: (...a: unknown[]) => kpisMock(...a),
    getLog: (...a: unknown[]) => logMock(...a),
  },
}));

vi.mock("../api/hooks", () => ({
  useProject: () => ({ data: projectState.data }),
}));

vi.mock("../i18n", () => ({
  useT: () => (key: string) => key,
}));

vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ tenantId: "acme-demo", projectId: "p1" }),
}));

vi.mock("../components/HelpIconButton", () => ({ default: () => null }));

import AgentLog from "./AgentLog";

/** Full-suite load can starve the default 1s wait; keep assertions strict. */
const settle = { timeout: 10_000 };

/** The KPI strip and the eval strip mount in the same render, once the log has loaded. */
async function waitForLoadedLog() {
  await waitFor(() => expect(kpisMock).toHaveBeenCalled(), settle);
}

const REPORT = {
  project_id: "p1",
  total: 12,
  ok: 10,
  refused: 1,
  clarify: 1,
  error: 0,
  rows: [],
  accuracy_score: 0.75,
  decomposition_regressions: 0,
  budget_stopped: null,
  decomposition_compared: 12,
  decomposition_unparseable: 0,
  regressed: false,
};

function renderPage(qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <QueryClientProvider client={qc}>
      <AgentLog />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  // A project-bound modeller: the tenant-level role is member, and the
  // project's caller_can_author carries the modeller authority.
  window.localStorage.setItem("user_role", "member");
  projectState.data = { id: "p1", display_name: "Project One", caller_can_author: true };
  kpisMock.mockResolvedValue({
    window_days: 7,
    total_turns: 0,
    ok_turns: 0,
    refused_turns: 0,
    citations_rate: 0,
    aggregate_route_rate: 0,
    judge_block_rate: 0,
    feedback_up: 0,
    feedback_down: 0,
    dlq_depth: 0,
  });
  logMock.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
  runEvalMock.mockResolvedValue(REPORT);
});

describe("AgentLog — the eval harness is reachable and reports its verdict", () => {
  it("explains an owner-disabled log without loading summaries or the eval harness", async () => {
    // Bug-12192: a direct URL must consume the service's disabled verdict.
    logMock.mockRejectedValue({
      isAxiosError: true,
      message: "Request failed with status code 404",
      response: { status: 404, data: { detail: { error_code: "AGENT_LOG_DISABLED" } } },
    });
    renderPage();
    expect(await screen.findByText("agentLog.disabled", {}, settle)).toBeInTheDocument();
    expect(kpisMock).not.toHaveBeenCalled();
    expect(screen.queryByText("agentLog.evalRunButton")).not.toBeInTheDocument();
    expect(screen.queryByText("agentLog.loadError")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("agentLog.filterToLabel")).not.toBeInTheDocument();
  });

  it("keeps an unrelated missing endpoint visible as an error", async () => {
    logMock.mockRejectedValue({
      isAxiosError: true,
      response: { status: 404, data: { detail: "Not Found" } },
    });
    renderPage();
    expect(await screen.findByText("agentLog.loadError", {}, settle)).toBeInTheDocument();
    expect(screen.queryByText("agentLog.disabled")).not.toBeInTheDocument();
    expect(kpisMock).not.toHaveBeenCalled();
  });

  it("runs the eval against the project in the route", async () => {
    renderPage();
    expect(await screen.findByText("agentLog.evalRunButton", {}, settle)).toBeInTheDocument();

    await userEvent.click(screen.getByText("agentLog.evalRunButton"));

    await waitFor(() => expect(runEvalMock).toHaveBeenCalledWith("p1"), settle);
    expect(await screen.findByText("agentLog.evalNotRegressed", {}, settle)).toBeInTheDocument();
  });

  it("states a regression as the verdict, not just as a count", async () => {
    // The server documents `regressed` as the flag a client gating on eval
    // accuracy must treat as a FAILED run whatever ok/refused/error say. A
    // strip that only printed the counts would report this run as 10 answered
    // out of 12 and say nothing about the regression.
    runEvalMock.mockResolvedValue({
      ...REPORT,
      regressed: true,
      decomposition_regressions: 2,
      rows: [
        { model_id: "sales", question: "Revenue?", status: "ok", decomposition_match: false,
          plan: { measures: ["margin"] }, decomposition_comparison: {
            fields: [{ field_name: "measures", matched: false, detail: "Missing revenue" }],
          } },
        { model_id: "sales", question: "Orders?", status: "error", decomposition_match: false,
          error: "Planner unavailable" },
        { model_id: "sales", question: "Customers?", status: "ok", decomposition_match: true,
          expected_decomposition: { measures: ["customer_count"] }, answer_text: "Three customers" },
      ],
    });

    renderPage();
    expect(await screen.findByText("agentLog.evalRunButton", {}, settle)).toBeInTheDocument();
    await userEvent.click(screen.getByText("agentLog.evalRunButton"));

    expect(await screen.findByText("agentLog.evalRegressed", {}, settle)).toBeInTheDocument();
    expect(screen.queryByText("agentLog.evalNotRegressed")).not.toBeInTheDocument();
    await userEvent.click(screen.getByText(/Revenue.*evalMismatch/));
    expect(screen.getByText(/Missing revenue/)).toBeVisible();
    expect(screen.getByText(/margin/)).toBeVisible();
    await userEvent.click(screen.getByText(/Orders.*evalMismatch/));
    expect(screen.getByText("Planner unavailable")).toBeVisible();
    await userEvent.click(screen.getByText(/Customers.*evalMatched/));
    expect(screen.getByText(/customer_count/)).toBeVisible();
    expect(screen.queryByText("Three customers")).toBeNull();
  });

  it.each([
    ["every question failed to run", { ok: 0, refused: 0, clarify: 0, error: 12 }, "agentLog.evalIncomplete"],
    ["no question was run", { total: 0, ok: 0, refused: 0, clarify: 0, error: 0 }, "agentLog.evalNoQuestions"],
  ])("does not call a run clean when %s", async (_label, counts, verdict) => {
    // Bug-13566: `regressed` counts only baselined questions, so a run that
    // answered nothing is not a regression; it is not a clean result either.
    runEvalMock.mockResolvedValue({ ...REPORT, ...counts, decomposition_compared: 0 });

    renderPage();
    expect(await screen.findByText("agentLog.evalRunButton", {}, settle)).toBeInTheDocument();
    await userEvent.click(screen.getByText("agentLog.evalRunButton"));

    expect(await screen.findByText(verdict, {}, settle)).toBeInTheDocument();
    expect(screen.queryByText("agentLog.evalNotRegressed")).not.toBeInTheDocument();
  });

  it("does not call a run clean when it stopped on an exhausted budget", async () => {
    runEvalMock.mockResolvedValue({
      ...REPORT,
      total: 1,
      ok: 1,
      refused: 0,
      clarify: 0,
      decomposition_compared: 1,
      budget_stopped: "daily_token_budget",
    });

    renderPage();
    expect(await screen.findByText("agentLog.evalRunButton", {}, settle)).toBeInTheDocument();
    await userEvent.click(screen.getByText("agentLog.evalRunButton"));

    expect(await screen.findByText("agentLog.evalBudgetStopped", {}, settle)).toBeInTheDocument();
    expect(screen.getByText("agentLog.evalPartial")).toBeInTheDocument();
    expect(screen.queryByText("agentLog.evalNotRegressed")).not.toBeInTheDocument();
  });

  it("does not offer the run to a role the server would refuse", async () => {
    // The endpoint is gated on the project modeller role and every run spends
    // LLM budget; offering the button to a viewer would only produce a 403.
    window.localStorage.setItem("user_role", "modeler");
    projectState.data = { id: "p1", display_name: "Project One", caller_can_author: false };

    renderPage();
    // Wait for the loaded log, so "no button" is a real absence rather than
    // an assertion made before the strips could render.
    await waitForLoadedLog();

    expect(screen.queryByText("agentLog.evalRunButton")).not.toBeInTheDocument();
    expect(runEvalMock).not.toHaveBeenCalled();
  });

  it("fails closed when project authoring capability is not yet loaded", async () => {
    window.localStorage.setItem("user_role", "modeler");
    projectState.data = undefined;

    renderPage();
    await waitForLoadedLog();

    expect(screen.queryByText("agentLog.evalRunButton")).not.toBeInTheDocument();
    expect(runEvalMock).not.toHaveBeenCalled();
  });
});

it("keeps keyboard focus on the same turn when new turns arrive", async () => {
  const turn = {
    turn_id: "a", user_message: "Revenue?", status: "ok", created_at: "2025-01-01T00:00:00Z",
    usage_input_tokens: 12, usage_output_tokens: 9, latency_ms: 30,
  };
  const newer = { ...turn, turn_id: "b", user_message: "Units?" };
  logMock.mockResolvedValueOnce({ items: [turn], total: 1, page: 1, page_size: 25 });
  const qc = new QueryClient();
  renderPage(qc);
  const row = await screen.findByRole("row", { name: /Revenue/ }, settle);
  within(row).getByRole("button").focus();
  logMock.mockResolvedValue({ items: [newer, turn], total: 2, page: 1, page_size: 25 });
  await qc.invalidateQueries({ queryKey: ["agent-log"] });
  await screen.findByText("Units?", {}, settle);
  expect(within(screen.getByRole("row", { name: /Revenue/ })).getByRole("button")).toHaveFocus();
});
