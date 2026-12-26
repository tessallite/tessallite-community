// Bug-10204 (FMS-03): the backend refuses a connection DELETE without
// `confirm=true`. This drives the real panel and the real `connectionsApi`
// client; only the HTTP transport (the axios adapter) is replaced, so the
// assertion is on the request that would actually reach the server.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { AxiosRequestConfig } from "axios";

const sent: AxiosRequestConfig[] = [];

vi.mock("axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("axios")>();
  const adapter = async (config: AxiosRequestConfig) => {
    sent.push(config);
    const isList = config.method === "get" && /\/connections$/.test(config.url ?? "");
    return {
      data: isList
        ? [{ id: "c1", display_name: "Sales DB", connection_type: "postgresql", config: {} }]
        : null,
      status: isList ? 200 : 204,
      statusText: "OK",
      headers: {},
      config,
    };
  };
  const create = (cfg: AxiosRequestConfig = {}) => actual.default.create({ ...cfg, adapter });
  return { ...actual, default: { ...actual.default, create } };
});

vi.mock("../../auth/explorerPrivileges", () => ({ canPerform: () => true }));

import ConnectionsPanel from "./ConnectionsPanel";
import { ConfirmProvider } from "../Confirm";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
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

const deletes = () => sent.filter((c) => c.method === "delete");

async function openDeleteDialog() {
  renderPanel();
  await screen.findByText("Sales DB");
  fireEvent.click(screen.getByTestId("DeleteIcon").closest("button")!);
  await screen.findByTestId("confirm-typed-input");
}

describe("ConnectionsPanel delete confirmation contract", () => {
  beforeEach(() => {
    sent.length = 0;
  });

  it("sends no DELETE when the user cancels", async () => {
    await openDeleteDialog();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByTestId("confirm-typed-input")).not.toBeInTheDocument(),
    );
    expect(deletes()).toHaveLength(0);
  });

  it("sends confirm=true only after the typed-name confirmation", async () => {
    await openDeleteDialog();
    const confirmButton = screen.getByTestId("confirm-action-button");
    expect(confirmButton).toBeDisabled();
    fireEvent.change(screen.getByTestId("confirm-typed-input"), {
      target: { value: "Sales DB" },
    });
    fireEvent.click(confirmButton);
    await waitFor(() => expect(deletes()).toHaveLength(1));
    expect(deletes()[0].url).toBe("/api/v1/projects/p1/connections/c1");
    expect(deletes()[0].params).toEqual({ confirm: true });
  });
});
