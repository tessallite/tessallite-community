// Bug-14602 / Bug-14599: re-pointing a source that deployed models read is
// saved only after the modeller confirms the listed models and reports, and the
// source's connector type follows the chosen connection. Bug-18859: a save that
// completes after its editor closed still refreshes the source list.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const update = vi.fn();
const create = vi.fn();
const confirm = vi.fn();
const savedSource = {
  id: "s1", model_id: "m1", project_connection_id: "pg", display_name: "Sales",
  source_type: "postgresql", default_schema: "public", config: { schema: "public" },
};
// What the server holds; the panel's source list reads it through its query.
let storedSources = [savedSource];

vi.mock("../../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/client")>();
  return {
    ...actual,
    sourcesApi: {
      ...actual.sourcesApi,
      list: () => Promise.resolve(storedSources),
      update: (...args: unknown[]) => update(...args),
      create: (...args: unknown[]) => create(...args),
    },
    modelTablesApi: { ...actual.modelTablesApi, list: vi.fn().mockResolvedValue([]) },
  };
});
vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useConnections: () => ({ data: [
    { id: "pg", display_name: "Production", connection_type: "postgresql" },
    { id: "bq", display_name: "Warehouse", connection_type: "bigquery" },
  ] }),
  useTargetAvailability: () => ({ scoped: false, contextKey: "draft", allows: () => true,
    reason: () => undefined, assertAvailable: () => {}, assertCurrent: () => {} }),
}));
vi.mock("./TargetPanel", () => ({ default: () => null }));
vi.mock("../Confirm", () => ({ useConfirm: () => confirm }));

import SourcesPanel from "./SourcesPanel";

const refusal = {
  response: { status: 409, data: { detail: {
    code: "SOURCE_REPOINT_CONFIRMATION_REQUIRED",
    message: "Confirm",
    deployed_models: [{ model_id: "m1", display_name: "Sales model",
      reports: [{ asset_type: "dashboard", asset_name: "Revenue" }] }],
    confirmation_token: "tok-1",
  } } },
};

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/projects/p1/models/m1"]}>
        <Routes>
          <Route path="/projects/:projectId/models/:modelId" element={<SourcesPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function repointToWarehouse() {
  fireEvent.click((await screen.findAllByTestId("EditIcon"))[0].closest("button")!);
  const dialog = await screen.findByRole("dialog");
  await userEvent.click(within(dialog).getAllByRole("combobox")[0]);
  await userEvent.click(screen.getByRole("option", { name: "Warehouse (bigquery)" }));
  // A BigQuery source names a dataset; the PostgreSQL default schema is cleared.
  const dataset = within(dialog).getByRole("textbox", { name: /Dataset/ });
  expect(dataset).toHaveValue("");
  await userEvent.type(dataset, "sales");
  await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
}

describe("SourcesPanel source re-point", () => {
  beforeEach(() => {
    update.mockReset();
    create.mockReset();
    confirm.mockReset();
    storedSources = [savedSource];
  });

  it.each([[true, 2], [false, 1]])(
    "lists the deployed models and reports, and saves again only when confirmed (%s)",
    async (confirmed, saves) => {
      update.mockRejectedValueOnce(refusal).mockResolvedValue({});
      confirm.mockResolvedValue(confirmed);
      renderPanel();
      await repointToWarehouse();

      await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
      render(<>{confirm.mock.calls[0][0].consequences}</>);
      expect(screen.getByText("Sales model")).toBeInTheDocument();
      expect(screen.getByText("Revenue (dashboard)")).toBeInTheDocument();
      await waitFor(() => expect(update).toHaveBeenCalledTimes(saves));
      expect(update.mock.calls[0][3]).toMatchObject({ project_connection_id: "bq", config: { schema: "sales" } });
      expect(update.mock.calls[0][3]).not.toHaveProperty("confirm_repoint");
      expect(update.mock.calls[0][3]).not.toHaveProperty("source_type");
      if (confirmed) {
        expect(update.mock.calls[1][3]).toMatchObject({
          project_connection_id: "bq",
          confirm_repoint: true,
          confirm_repoint_token: "tok-1",
        });
      }
      // The refusal awaiting confirmation is not shown as a failed save.
      expect(screen.queryByText("Failed to update source.")).not.toBeInTheDocument();
    },
  );

  it("retries the exact submitted request even when editor fields change while it is pending", async () => {
    let rejectFirst!: (reason: unknown) => void;
    update
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectFirst = reject; }))
      .mockResolvedValueOnce({});
    confirm.mockResolvedValue(true);
    renderPanel();
    await repointToWarehouse();

    const dialog = await screen.findByRole("dialog");
    const dataset = within(dialog).getByRole("textbox", { name: /Dataset/ });
    await userEvent.clear(dataset);
    await userEvent.type(dataset, "changed_after_save");

    rejectFirst(refusal);
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(2));
    expect(update.mock.calls[1][3]).toMatchObject({
      display_name: "Sales",
      project_connection_id: "bq",
      default_schema: "sales",
      config: { schema: "sales" },
      confirm_repoint: true,
      confirm_repoint_token: "tok-1",
    });
  });

  it("refreshes the source list from a late save without closing a newer editor", async () => {
    let resolveFirst!: (value: unknown) => void;
    update
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve; }))
      .mockResolvedValueOnce({});
    confirm.mockResolvedValue(true);
    renderPanel();
    await repointToWarehouse();

    let dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    fireEvent.click((await screen.findAllByTestId("EditIcon"))[0].closest("button")!);
    dialog = await screen.findByRole("dialog");

    expect(screen.getByText("postgresql · public")).toBeInTheDocument();
    storedSources = [{
      ...savedSource, project_connection_id: "bq", source_type: "bigquery",
      default_schema: "sales", config: { schema: "sales" },
    }];
    resolveFirst({});
    await waitFor(() => expect(screen.getByText("bigquery · sales")).toBeInTheDocument());
    expect(update).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
