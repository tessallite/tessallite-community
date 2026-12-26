import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DbtImportPanel from "./DbtImportPanel";
import { dbtImportApi } from "../../../api/importExportApi";

// F-020-03 / G-020-03: the SPA must PREVIEW the loss/warning report (dry-run)
// before the models are created, so a migration engineer sees what will not
// transfer. Import is blocked until a preview of the current file exists.
vi.mock("../../../api/importExportApi", () => ({
  dbtImportApi: { importDbt: vi.fn() },
}));

const importDbt = dbtImportApi.importDbt as ReturnType<typeof vi.fn>;

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DbtImportPanel projectId="p1" />
    </QueryClientProvider>,
  );
}

async function chooseFile() {
  const file = new File(["metrics: []"], "dbt.yml", { type: "text/yaml" });
  const input = document.querySelector('input[type="file"]') as HTMLInputElement;
  await userEvent.upload(input, file);
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("DbtImportPanel preview-before-apply (F-020-03)", () => {
  it("blocks Import until a preview is run, and previews with dry_run", async () => {
    importDbt.mockResolvedValue({
      models_parsed: 2,
      models_created: 0,
      model_names: ["orders", "customers"],
      warnings: [
        { kind: "measure_disabled", detail: "cumulative metric skipped" },
      ],
    });
    renderPanel();
    await chooseFile();

    const importBtn = screen.getByRole("button", { name: /^Import$/i });
    expect(importBtn).toBeDisabled(); // no preview yet

    await userEvent.click(screen.getByRole("button", { name: /Preview/i }));
    // Preview call carries dry_run=true.
    await waitFor(() => expect(importDbt).toHaveBeenCalledTimes(1));
    expect(importDbt.mock.calls[0][2]).toBe(true);

    // The warning report is shown before apply.
    expect(
      await screen.findByTestId("import-warning-alerts"),
    ).toBeInTheDocument();
    // Import is now enabled.
    expect(screen.getByRole("button", { name: /^Import$/i })).not.toBeDisabled();
  });

  it("applies with dry_run=false after a preview", async () => {
    importDbt.mockResolvedValue({
      models_parsed: 1,
      models_created: 0,
      model_names: ["orders"],
      warnings: [],
    });
    renderPanel();
    await chooseFile();
    await userEvent.click(screen.getByRole("button", { name: /Preview/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Import$/i })).not.toBeDisabled(),
    );

    importDbt.mockResolvedValueOnce({
      models_parsed: 1,
      models_created: 1,
      model_names: ["orders"],
      warnings: [],
    });
    await userEvent.click(screen.getByRole("button", { name: /^Import$/i }));
    await waitFor(() => expect(importDbt).toHaveBeenCalledTimes(2));
    // The apply call is not a dry run.
    expect(importDbt.mock.calls[1][2]).toBe(false);
  });

  it("passes the import parameters to the preview and the import (Lane 9)", async () => {
    importDbt.mockResolvedValue({ models_parsed: 1, models_created: 0, model_names: ["orders"], warnings: [] });
    renderPanel();
    await chooseFile();
    await userEvent.type(screen.getByLabelText(/Model name/i), "Q3 Revenue");
    await userEvent.click(screen.getByRole("button", { name: /Preview/i }));
    await waitFor(() => expect(importDbt).toHaveBeenCalledTimes(1));
    expect(importDbt.mock.calls[0][3]).toEqual({ model_name: "Q3 Revenue" });
    await userEvent.click(screen.getByRole("button", { name: /^Import$/i }));
    await waitFor(() => expect(importDbt).toHaveBeenCalledTimes(2));
    expect(importDbt.mock.calls[1][3]).toEqual({ model_name: "Q3 Revenue" });
  });

  it("shows the backend reason when the preview is refused (Bug-10531)", async () => {
    importDbt.mockRejectedValue(Object.assign(new Error("Request failed with status code 422"), {
      response: { data: { detail: "metrics[0] has no type" } },
    }));
    renderPanel();
    await chooseFile();
    await userEvent.click(screen.getByRole("button", { name: /Preview/i }));

    expect(await screen.findByText("metrics[0] has no type")).toBeInTheDocument();
    expect(screen.queryByText(/status code 422/)).not.toBeInTheDocument();
  });

  // Bug-14568, Bug-19383: the dbt parser refuses a malformed file with
  // detail.errors naming the file and field.
  it("shows the parser's file and field diagnostic and keeps Import disabled when the preview is refused", async () => {
    importDbt.mockRejectedValueOnce(Object.assign(new Error("Request failed with status code 422"), {
      response: { data: { detail: { errors: ["orders.yml.semantic_models must be a list"] } } },
    }));
    renderPanel();
    await chooseFile();
    await userEvent.click(screen.getByRole("button", { name: /Preview/i }));

    expect(await screen.findByText("orders.yml.semantic_models must be a list")).toBeInTheDocument();
    expect(screen.queryByText(/status code 422/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Import$/i })).toBeDisabled();
  });

  // Bug-14749: a preview of other inputs must not unlock Import.
  it("withdraws the preview when an import parameter changes", async () => {
    importDbt.mockResolvedValue({ models_parsed: 1, models_created: 0, model_names: ["orders"], warnings: [] });
    renderPanel();
    await chooseFile();
    await userEvent.click(screen.getByRole("button", { name: /Preview/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Import$/i })).not.toBeDisabled(),
    );

    await userEvent.type(screen.getByLabelText(/Model name/i), "Q3 Revenue");
    expect(screen.getByRole("button", { name: /^Import$/i })).toBeDisabled();
    expect(screen.queryByText("orders")).not.toBeInTheDocument();
    expect(importDbt).toHaveBeenCalledTimes(1);
  });
});
