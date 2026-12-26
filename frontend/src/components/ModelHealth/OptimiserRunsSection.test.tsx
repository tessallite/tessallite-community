import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AxiosError } from "axios";
import { useBuilderStore } from "../../store/builderStore";

const { listRuns, getRuleRuns } = vi.hoisted(() => ({ listRuns: vi.fn(), getRuleRuns: vi.fn() }));
vi.mock("../../api/client", () => ({
  aiOptimizerApi: { listRuns },
  optimizerApiClient: { getRuns: getRuleRuns },
}));
import { OptimiserRunsSection } from "./ModelHealthPanel";

const failedSweep = {
  ran_at: "2026-01-01T01:00:00Z", triggered_by: "manual_model:m", candidates_found: 14,
  aggregates_created: 11, errors: ["source unavailable"],
};

function historyClient(retry: number | false) {
  return new QueryClient({ defaultOptions: { queries: { retry, retryDelay: 0, staleTime: 30_000 } } });
}

function mount(client = historyClient(false)) {
  const tree = () => <QueryClientProvider client={client}><OptimiserRunsSection projectId="p" modelId="m" /></QueryClientProvider>;
  const view = render(tree());
  return { client, unmount: view.unmount, rerenderSection: () => view.rerender(tree()) };
}

describe("Model Health optimizer history", () => {
  beforeEach(() => {
    listRuns.mockReset();
    getRuleRuns.mockReset().mockResolvedValue([]);
    localStorage.setItem("tenant_id", "tenant");
    localStorage.setItem("user_role", "member");
    useBuilderStore.getState().setReadOnly(false);
  });

  it.each(["viewer", "tenant_admin"])("explains unavailable optimizer history in the read-only Builder for %s", async (role) => {
    localStorage.setItem("user_role", role);
    useBuilderStore.getState().setReadOnly(true);
    mount();
    expect(await screen.findByText("Optimizer diagnostics require model authoring access.")).toBeInTheDocument();
    expect(listRuns).not.toHaveBeenCalled();
    expect(getRuleRuns).not.toHaveBeenCalled();
  });

  it("keeps a modeller's AI runs visible while removing cached administrator sweep counts and failures", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    listRuns.mockResolvedValue([{ id: "run", started_at: "2026-01-01T00:00:00Z", status: "completed", aggregates_created: 3 }]);
    getRuleRuns.mockResolvedValue([failedSweep]);
    const { client, rerenderSection } = mount();
    expect(await screen.findByText("3")).toBeInTheDocument();
    const ruleRow = (await screen.findByText("Rule-based")).closest("tr")!;
    expect(within(ruleRow).getByText("11")).toBeInTheDocument();
    expect(within(ruleRow).getByText("Failed")).toBeInTheDocument();

    localStorage.setItem("user_role", "member");
    rerenderSection();
    expect(screen.getByText("3")).toBeInTheDocument();
    expect(screen.queryByText("Rule-based")).not.toBeInTheDocument();
    expect(screen.queryByText("11")).not.toBeInTheDocument();
    expect(screen.queryByText("Failed")).not.toBeInTheDocument();
    await act(() => client.invalidateQueries({ queryKey: ["optimizerRuns"] }));
    expect(getRuleRuns).toHaveBeenCalledOnce();
  });

  it("loads tenant history without showing cached system administrator counts", async () => {
    localStorage.setItem("user_role", "system_admin");
    listRuns.mockResolvedValue([]);
    getRuleRuns.mockResolvedValueOnce([failedSweep]);
    const { rerenderSection } = mount();
    expect(await screen.findByText("11")).toBeInTheDocument();

    localStorage.setItem("user_role", "tenant_admin");
    getRuleRuns.mockResolvedValueOnce([{ ...failedSweep, aggregates_created: 7, errors: [] }]);
    rerenderSection();
    expect(screen.queryByText("11")).not.toBeInTheDocument();
    expect(await screen.findByText("7")).toBeInTheDocument();
  });

  it.each([401, 403])("discards cached sweeps on HTTP %s without retrying the denied request", async (status) => {
    localStorage.setItem("user_role", "tenant_admin");
    listRuns.mockResolvedValue([]);
    getRuleRuns.mockResolvedValueOnce([failedSweep]);
    const { client, rerenderSection } = mount(historyClient(1));
    const ruleRow = (await screen.findByText("Rule-based")).closest("tr")!;
    expect(within(ruleRow).getByText("11")).toBeInTheDocument();
    expect(within(ruleRow).getByText("Failed")).toBeInTheDocument();

    getRuleRuns.mockRejectedValue(new AxiosError("Request denied", undefined, undefined, undefined, {
      status,
    } as AxiosError["response"]));
    await act(() => client.invalidateQueries({ queryKey: ["optimizerRuns"] }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Optimizer history could not be loaded");
    expect(screen.queryByText("Rule-based")).not.toBeInTheDocument();
    expect(screen.queryByText("11")).not.toBeInTheDocument();
    expect(screen.queryByText("Failed")).not.toBeInTheDocument();
    expect(getRuleRuns).toHaveBeenCalledTimes(2);

    getRuleRuns.mockRejectedValue(new Error("Network unavailable"));
    await act(() => client.invalidateQueries({ queryKey: ["optimizerRuns"] }));
    rerenderSection();
    expect(getRuleRuns).toHaveBeenCalledTimes(4);
    expect(screen.queryByText("Rule-based")).not.toBeInTheDocument();
    expect(screen.queryByText("11")).not.toBeInTheDocument();

    getRuleRuns.mockResolvedValueOnce([{ ...failedSweep, aggregates_created: 7, errors: [] }]);
    await act(() => client.invalidateQueries({ queryKey: ["optimizerRuns"] }));
    expect(await screen.findByText("7")).toBeInTheDocument();
    expect(screen.queryByText("11")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("discards denied history even when the user leaves during the refresh", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    listRuns.mockResolvedValue([]);
    getRuleRuns.mockResolvedValueOnce([failedSweep]);
    const { client, unmount } = mount(historyClient(1));
    expect(await screen.findByText("11")).toBeInTheDocument();

    let rejectRefresh!: (error: Error) => void;
    getRuleRuns.mockImplementationOnce(() => new Promise((_, reject) => {
      rejectRefresh = reject;
    }));
    const refresh = client.invalidateQueries({ queryKey: ["optimizerRuns"] });
    unmount();
    rejectRefresh(new AxiosError("Session expired", undefined, undefined, undefined, {
      status: 401,
    } as AxiosError["response"]));
    await refresh;

    getRuleRuns.mockResolvedValueOnce([{ ...failedSweep, aggregates_created: 7, errors: [] }]);
    mount(client);
    expect(screen.queryByText("11")).not.toBeInTheDocument();
    expect(await screen.findByText("7")).toBeInTheDocument();
  });

  it("shows a skipped sweep and its notice instead of a completed run", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    listRuns.mockResolvedValue([]);
    getRuleRuns.mockResolvedValue([{
      ran_at: "2026-01-01T02:00:00Z", triggered_by: "manual_model:m", candidates_found: 0,
      aggregates_created: 0, errors: [], skipped: true,
      notices: [{ reason: "sweep_busy", tenant_id: "tenant", model_id: "m" }],
    }]);
    mount();
    const ruleRow = (await screen.findByText("Rule-based")).closest("tr")!;
    expect(within(ruleRow).getByText("Skipped")).toBeInTheDocument();
    expect(within(ruleRow).getByText("Another sweep prevented work for tenant.")).toBeInTheDocument();
    expect(within(ruleRow).queryByText("Completed")).not.toBeInTheDocument();
    expect(getRuleRuns).toHaveBeenCalledWith("m");
  });

  it("shows a read failure instead of an empty history", async () => {
    listRuns.mockRejectedValue(new Error("access unavailable"));
    mount();
    expect(await screen.findByText("Optimizer history could not be loaded. Try again or contact your administrator.")).toBeInTheDocument();
  });
});
