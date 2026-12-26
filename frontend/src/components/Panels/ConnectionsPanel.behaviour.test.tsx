// Constitution 4.17: a connection shows the behaviour its probes measured, and
// testing it measures it again.
import { beforeEach, describe, it, expect, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { AxiosRequestConfig } from "axios";
import { useBuilderStore } from "../../store/builderStore";

const testState = vi.hoisted(() => ({
  calls: [] as string[],
  canManage: true,
  connectionsLoadFailed: false,
  connections: [] as Array<Record<string, unknown>>,
  testResponses: {} as Record<string, { ok: boolean; detail?: string; behaviour?: string }>,
  throwTestIds: [] as string[],
  measureOnTest: [] as string[],
  activeTests: 0,
  maxConcurrentTests: 0,
}));

vi.mock("axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("axios")>();
  const adapter = async (config: AxiosRequestConfig) => {
    const method = config.method?.toUpperCase() ?? "GET";
    const url = String(config.url ?? "");
    testState.calls.push(`${method} ${url}`);

    let data: unknown = {};
    if (method === "GET" && url === "/api/v1/projects/p1/connections") {
      if (testState.connectionsLoadFailed) throw new Error("Could not reach the server");
      data = structuredClone(testState.connections);
    } else if (method === "POST" && url.endsWith("/test")) {
      const connectionId = url.match(/\/connections\/([^/]+)\/test$/)?.[1] ?? "";
      testState.activeTests += 1;
      testState.maxConcurrentTests = Math.max(
        testState.maxConcurrentTests,
        testState.activeTests,
      );
      await new Promise((resolve) => setTimeout(resolve, 10));
      testState.activeTests -= 1;
      if (testState.throwTestIds.includes(connectionId)) {
        throw new Error("simulated connection failure");
      }
      data = testState.testResponses[connectionId] ?? { ok: true, behaviour: "measured" };
      if (testState.measureOnTest.includes(connectionId)) {
        const row = testState.connections.find((connection) => connection.id === connectionId);
        if (row) row.behaviour_measured_at = "2026-11-03T03:00:00+00:00";
      }
    }

    return {
      data,
      status: 200,
      statusText: "OK",
      headers: {},
      config,
    };
  };
  const create = (cfg: AxiosRequestConfig = {}) => actual.default.create({ ...cfg, adapter });
  return { ...actual, default: { ...actual.default, create } };
});

vi.mock("../../auth/explorerPrivileges", () => ({
  canPerform: () => testState.canManage,
}));

import ConnectionsPanel from "./ConnectionsPanel";
import { ConfirmProvider } from "../Confirm";

function connection(
  id: string,
  displayName: string,
  fields: Record<string, unknown> = {},
) {
  return {
    id,
    display_name: displayName,
    connection_type: "postgresql",
    config: {},
    ...fields,
  };
}

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/projects/p1"]}>
          <Routes>
            <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  testState.calls = [];
  testState.canManage = true;
  testState.connectionsLoadFailed = false;
  testState.connections = [
    connection("c1", "Finance SQL Server", {
      connection_type: "sqlserver",
      behaviour_measured_at: "2026-10-22T10:00:00+00:00",
      behaviour_warnings: ["text_ignores_case", "text_ignores_trailing_spaces", "sum_raises_on_overflow", "average_needs_connection_test", "arithmetic_needs_connection_test"],
    }),
    connection("c2", "Warehouse", {
      connection_type: "bigquery",
      behaviour_measured_at: "2026-10-22T10:00:00+00:00",
      behaviour_warnings: [],
    }),
    connection("c3", "Legacy PG"),
  ];
  testState.testResponses = {};
  testState.throwTestIds = [];
  testState.measureOnTest = [];
  testState.activeTests = 0;
  testState.maxConcurrentTests = 0;
  useBuilderStore.getState().clearGlobalMessage();
});

it("retries a failed load and shows the recovered connections", async () => {
  testState.connectionsLoadFailed = true;
  renderPanel();

  expect(await screen.findByRole("alert")).toHaveTextContent(/connections could not be loaded/i);
  expect(screen.queryByText("None")).toBeNull();
  testState.connectionsLoadFailed = false;
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Warehouse")).toBeVisible();
});

describe("ConnectionsPanel measured behaviour (constitution 4.17)", () => {
  it("shows measured warnings, identifies unmeasured connections, and refreshes after Test", async () => {
    renderPanel();
    await screen.findByText("Finance SQL Server");

    expect(screen.getByText(/ignores upper and lower case/)).toBeInTheDocument();
    expect(screen.getByText(/ignores trailing spaces/)).toBeInTheDocument();
    expect(screen.getByText(/Average behaviour needs a new connection test/)).toBeInTheDocument();
    expect(screen.getByText(/Arithmetic behaviour needs a new connection test/)).toBeInTheDocument();
    expect(screen.getByText(/This warning does not stop aggregates from answering queries; only extreme totals may differ/)).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByText(/An aggregate or pocket on another connection answers only when the query behaviour it needs is proven equivalent; otherwise the source answers/)).toBeInTheDocument();
    expect(screen.getAllByText(/Behaviour checked/)).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Test unmeasured connections (1)" })).toBeInTheDocument();

    await userEvent.click(screen.getAllByRole("button", { name: "Test" })[0]);
    expect(testState.calls).toContain("POST /api/v1/projects/p1/connections/c1/test");
    await waitFor(() => expect(
      testState.calls.filter((call) => call === "GET /api/v1/projects/p1/connections"),
    ).toHaveLength(2));
  });

  it.each(["incomplete", "not_measured"])(
    "says what to do when the checks of a tested connection end %s, although an earlier check is on record",
    async (behaviour) => {
      testState.testResponses.c2 = { ok: true, behaviour };
      renderPanel();
      await screen.findByText("Warehouse");
      await userEvent.click(screen.getAllByRole("button", { name: "Test" })[1]);

      expect(await screen.findByText(/connection works; behaviour checks did not finish/)).toBeInTheDocument();
      expect(useBuilderStore.getState().globalMessage).toMatchObject({
        severity: "warning",
        text: expect.stringMatching(/results are right, but some may be slower.*Test the connection again/),
      });
    },
  );

  it("tests only unmeasured configured connections sequentially and reports ping and profile separately", async () => {
    testState.connections = [
      connection("measured", "Measured", { behaviour_measured_at: "2026-10-22T10:00:00+00:00" }),
      connection("reachable", "Reachable but unmeasured"),
      connection("missing-creds", "Credentials required", { credentials_required: true }),
      connection("failed", "Unreachable"),
      connection("measured-during-probe", "Measured during probe"),
    ];
    testState.testResponses.reachable = { ok: true, behaviour: "not_measured" };
    testState.testResponses.failed = { ok: false, detail: "timeout" };
    testState.measureOnTest = ["measured-during-probe"];

    renderPanel();
    await screen.findByText("Reachable but unmeasured");
    await userEvent.click(screen.getByRole("button", { name: "Test unmeasured connections (3)" }));

    expect(await screen.findAllByText("Connection reachable")).toHaveLength(2);
    await screen.findByText("Connection test failed: timeout");
    await screen.findByText("Behaviour profile measured");
    expect(screen.getByText("Behaviour profile not measured")).toBeInTheDocument();
    expect(screen.getByText(/behaviour checks did not finish.*Test the connection again/)).toBeInTheDocument();
    expect(testState.calls).toContain("POST /api/v1/projects/p1/connections/reachable/test");
    expect(testState.calls).toContain("POST /api/v1/projects/p1/connections/failed/test");
    expect(testState.calls).toContain("POST /api/v1/projects/p1/connections/measured-during-probe/test");
    expect(testState.calls).not.toContain("POST /api/v1/projects/p1/connections/measured/test");
    expect(testState.calls).not.toContain("POST /api/v1/projects/p1/connections/missing-creds/test");
    expect(
      testState.calls.indexOf("POST /api/v1/projects/p1/connections/reachable/test"),
    ).toBeLessThan(testState.calls.indexOf("POST /api/v1/projects/p1/connections/failed/test"));
    expect(
      testState.calls.indexOf("POST /api/v1/projects/p1/connections/failed/test"),
    ).toBeLessThan(testState.calls.indexOf("POST /api/v1/projects/p1/connections/measured-during-probe/test"));
    expect(testState.maxConcurrentTests).toBe(1);
    expect(
      testState.calls.filter((call) => call === "GET /api/v1/projects/p1/connections"),
    ).toHaveLength(2);
    await waitFor(() => expect(useBuilderStore.getState().globalMessage?.text).toBe(
      "Bulk test finished. Reachable connections: 2. Behaviour profiles measured: 1. Connection tests failed: 1.",
    ));
  });

  it("replaces a prior single-Test error when the connection later passes in bulk", async () => {
    testState.connections = [connection("c1", "Recovering connection")];
    testState.throwTestIds = ["c1"];

    renderPanel();
    await screen.findByText("Recovering connection");
    await userEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByText(/simulated connection failure/)).toBeInTheDocument();

    testState.throwTestIds = [];
    testState.measureOnTest = ["c1"];
    await userEvent.click(screen.getByRole("button", { name: "Test unmeasured connections (1)" }));

    expect(await screen.findByText("Connection reachable")).toBeInTheDocument();
    expect(await screen.findByText("Behaviour profile measured")).toBeInTheDocument();
    expect(screen.queryByText(/simulated connection failure/)).toBeNull();
  });

  it("keeps the bulk Test action behind connection management permission", async () => {
    testState.canManage = false;
    renderPanel();
    await screen.findByText("Legacy PG");

    expect(screen.queryByRole("button", { name: /Test unmeasured connections/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
    expect(testState.calls.filter((call) => call.includes("/test"))).toHaveLength(0);
  });
});
