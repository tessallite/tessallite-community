import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { connectionsApi, modelsApi, targetsApi } from "../../api/client";
import type { Connection, Model, Target } from "../../api/types";
import en, { I18nContext } from "../../i18n";
import { ConfirmProvider } from "../Confirm";
import TargetPanel from "./TargetPanel";

vi.mock("../../api/client", () => ({
  connectionsApi: { list: vi.fn() },
  modelsApi: { get: vi.fn() },
  targetsApi: { list: vi.fn(), update: vi.fn(), delete: vi.fn() },
}));

const PROJECT = "sales";
const MODEL = "orders";
const DEFAULT_TARGET: Target = {
  id: "default-target",
  model_id: MODEL,
  project_connection_id: "bigquery-connection",
  display_name: "Order summaries",
  target_type: "bigquery",
  config: { dataset: "summaries", schema: "legacy_alias", options: { region: "eu" } },
};
const OTHER_TARGET: Target = {
  ...DEFAULT_TARGET,
  id: "pocket-target",
  display_name: "Order pockets",
  config: { schema: "legacy_pockets", options: { region: "us" } },
};

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MemoryRouter initialEntries={[`/projects/${PROJECT}/models/${MODEL}`]}>
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <ConfirmProvider>
            <Routes>
              <Route path="/projects/:projectId/models/:modelId" element={<TargetPanel />} />
            </Routes>
          </ConfirmProvider>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return qc;
}

describe("storage target editing", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(modelsApi.get).mockResolvedValue({ target_id: DEFAULT_TARGET.id } as Model);
    vi.mocked(connectionsApi.list).mockResolvedValue([{
      id: "bigquery-connection",
      connection_type: "bigquery",
      display_name: "BigQuery",
      config: {},
      created_at: "",
    } satisfies Connection]);
    vi.mocked(targetsApi.list).mockResolvedValue([OTHER_TARGET, DEFAULT_TARGET]);
    vi.mocked(targetsApi.update).mockResolvedValue(DEFAULT_TARGET);
  });

  it("renames the selected target after a refetch without rewriting its storage options", async () => {
    const qc = renderPanel();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit target Order summaries" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByRole("textbox", { name: "Dataset" })).toHaveValue("summaries");

    vi.mocked(targetsApi.list).mockResolvedValue([DEFAULT_TARGET, OTHER_TARGET]);
    await act(() => qc.invalidateQueries({ queryKey: ["targets", PROJECT, MODEL] }));
    const name = dialog.getByRole("textbox", { name: /display name/i });
    await user.clear(name);
    await user.type(name, "Renamed summaries");
    await user.click(dialog.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(targetsApi.update).toHaveBeenCalledWith(PROJECT, MODEL, DEFAULT_TARGET.id, {
      display_name: "Renamed summaries",
    }));
  });

  it("warns before moving a legacy dataset and leaves the editor open when saving fails", async () => {
    vi.mocked(targetsApi.update).mockRejectedValue({
      response: { data: { detail: "Dataset is unavailable" } },
    });
    renderPanel();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit target Order pockets" }));
    const dialog = within(screen.getByRole("dialog"));
    const dataset = dialog.getByRole("textbox", { name: "Dataset" });
    expect(dataset).toHaveValue("legacy_pockets");
    await user.clear(dataset);
    await user.type(dataset, "pockets_eu");
    expect(dialog.getByRole("alert")).toHaveTextContent(/invalidates aggregates, pockets and stored Named Query results/);
    await user.click(dialog.getByRole("button", { name: "Save" }));

    expect(await dialog.findByText("Dataset is unavailable")).toBeInTheDocument();
    expect(dataset).toHaveValue("pockets_eu");
    expect(targetsApi.update).toHaveBeenCalledWith(PROJECT, MODEL, OTHER_TARGET.id, {
      storage_namespace: "pockets_eu",
    });
  });

  it("shows the refusal when clearing the selected target fails", async () => {
    vi.mocked(targetsApi.delete).mockRejectedValue({
      response: { data: { detail: "This target is still in use" } },
    });
    renderPanel();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Clear target Order pockets" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Clear target" }));
    expect(await screen.findByText("This target is still in use")).toBeInTheDocument();
    await waitFor(() => expect(targetsApi.delete).toHaveBeenCalledWith(PROJECT, MODEL, OTHER_TARGET.id));
    expect(await screen.findByRole("button", { name: "Edit target Order pockets" })).toBeEnabled();
  });
});
