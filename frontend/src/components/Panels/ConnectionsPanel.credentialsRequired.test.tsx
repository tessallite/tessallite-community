// Bug-10551: an imported connection with no stored credentials must say so in
// the Connections panel instead of looking like a working connection.
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { AxiosRequestConfig } from "axios";

vi.mock("axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("axios")>();
  const adapter = async (config: AxiosRequestConfig) => ({
    data: [
      { id: "c1", display_name: "BQ-conn-large", connection_type: "bigquery", config: {}, credentials_required: true },
      { id: "c2", display_name: "Sales DB", connection_type: "postgresql", config: {}, credentials_required: false },
    ],
    status: 200,
    statusText: "OK",
    headers: {},
    config,
  });
  const create = (cfg: AxiosRequestConfig = {}) => actual.default.create({ ...cfg, adapter });
  return { ...actual, default: { ...actual.default, create } };
});

vi.mock("../../auth/explorerPrivileges", () => ({ canPerform: () => true }));

import ConnectionsPanel from "./ConnectionsPanel";
import { ConfirmProvider } from "../Confirm";

describe("ConnectionsPanel credentials-required state (Bug-10551)", () => {
  it("marks only the connection without stored credentials", async () => {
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
    await screen.findByText("BQ-conn-large");
    const flagged = screen.getAllByText(/credentials required/i);
    expect(flagged).toHaveLength(1);
    expect(flagged[0].closest("li")?.textContent).toContain("BQ-conn-large");
  });
});
