import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import ModelImportPanel from "./ModelImportPanel";
import { connectionsApi } from "../../../api/client";
import { importExportApi } from "../../../api/importExportApi";

vi.mock("../../../api/client", () => ({
  connectionsApi: {
    list: vi.fn(),
  },
}));

vi.mock("../../../api/importExportApi", () => ({
  importExportApi: {
    importModel: vi.fn(),
  },
}));

vi.mock("../../../i18n", () => ({
  useT: () => (key: string, vars?: Record<string, unknown>) =>
    vars?.format ? `${key}:${String(vars.format)}` : key,
}));

const listConnections = connectionsApi.list as ReturnType<typeof vi.fn>;
const importModel = importExportApi.importModel as ReturnType<typeof vi.fn>;

function legacyBundle() {
  return {
    schema_version: 1,
    export_format: "tessallite-model/v1",
    exported_at: "2026-01-01T00:00:00Z",
    exported_from: {},
    model_display_name: "Sales Model",
    model_slug: "sales-model",
    snapshot: {
      data_sources: [
        {
          project_connection_id: "source-1",
          display_name: "Legacy Source",
          source_type: "import_placeholder",
        },
      ],
      data_targets: [],
    },
  };
}

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ModelImportPanel projectId="project-1" />
    </QueryClientProvider>,
  );
}

async function loadLegacyBundle() {
  const file = new File([JSON.stringify(legacyBundle())], "model.json", {
    type: "application/json",
  });
  const input = document.querySelector(
    'input[type="file"]',
  ) as HTMLInputElement;
  await userEvent.upload(input, file);
  await screen.findByText(/Legacy Source \(import_placeholder\)/);
}

beforeEach(() => {
  vi.clearAllMocks();
  listConnections.mockResolvedValue([
    {
      id: "conn-pg",
      display_name: "Postgres local",
      connection_type: "postgresql",
    },
    {
      id: "conn-bq",
      display_name: "BigQuery local",
      connection_type: "bigquery",
    },
  ]);
  importModel.mockResolvedValue({
    model_id: "model-1",
    slug: "sales-model",
    display_name: "Sales Model",
    deployed_version_id: null,
  });
});

describe("ModelImportPanel connection mapping", () => {
  it("shows the publication refusal and lets the modeller retry as a draft import", async () => {
    const reason = "Deployment refused because measured join-population effects exceed the system threshold.";
    importModel.mockRejectedValueOnce({
      response: {
        data: {
          detail: {
            code: "JOIN_POPULATION_BLOCKED",
            message: reason,
            threshold: 0.15,
            joins: [{
              join_id: "join-1",
              join_label: "Sales.customer_id ↔ Customer.id",
              population_participation: "undeclared",
              status: "BLOCKED",
              row_effect_ratio: 0.25,
              reason: "measured row effect exceeds threshold",
            }],
          },
        },
      },
    });
    renderPanel();
    const user = userEvent.setup();
    await loadLegacyBundle();
    await user.click(await screen.findByRole("combobox"));
    await user.click(within(await screen.findByRole("listbox")).getByText("Postgres local"));

    const deploy = screen.getByRole("checkbox");
    const submit = screen.getByRole("button", { name: "importDialog.importButton" });
    await user.click(deploy);
    await user.click(submit);
    expect(await screen.findByText("Sales.customer_id ↔ Customer.id")).toBeInTheDocument();

    await user.click(deploy);
    await user.click(submit);
    await waitFor(() => expect(importModel).toHaveBeenLastCalledWith(
      "project-1", expect.objectContaining({ deploy_immediately: false }),
    ));
  });

  it("does not dead-end legacy importer stubs whose source_type has no local connection_type match", async () => {
    renderPanel();
    const user = userEvent.setup();

    await loadLegacyBundle();

    await user.click(await screen.findByRole("combobox"));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("Postgres local")).toBeInTheDocument();
    expect(within(listbox).getByText("BigQuery local")).toBeInTheDocument();

    await user.click(within(listbox).getByText("Postgres local"));
    await user.click(screen.getByRole("button", { name: "importDialog.importButton" }));

    await waitFor(() => expect(importModel).toHaveBeenCalledTimes(1));
    expect(importModel.mock.calls[0][0]).toBe("project-1");
    expect(importModel.mock.calls[0][1]).toMatchObject({
      target_project_id: "project-1",
      target_slug: "sales-model",
      target_display_name: "Sales Model",
      connection_mapping: { "source-1": "conn-pg" },
    });
    expect(importModel.mock.calls[0][1].bundle).not.toHaveProperty(
      "connections_required",
    );
  });

  it("offers a typed source only connections of its own connector type", async () => {
    renderPanel();
    const user = userEvent.setup();
    const file = new File([JSON.stringify({
      ...legacyBundle(),
      connections_required: [
        { id: "source-1", role: "source", display_name: "Warehouse", connection_type: "bigquery" },
        { id: "source-2", role: "source", display_name: "Lake", connection_type: "snowflake" },
      ],
    })], "model.json", { type: "application/json" });
    await userEvent.upload(document.querySelector('input[type="file"]') as HTMLInputElement, file);
    await screen.findByText(/Warehouse \(bigquery\)/);

    const [warehouse, lake] = screen.getAllByRole("combobox");
    await user.click(warehouse);
    let listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("BigQuery local")).toBeInTheDocument();
    expect(within(listbox).queryByText("Postgres local")).not.toBeInTheDocument();
    await user.keyboard("{Escape}");

    // No local Snowflake connection: nothing of another type is offered.
    await user.click(lake);
    listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("importDialog.noCompatibleConn")).toBeInTheDocument();
    expect(within(listbox).queryByText("Postgres local")).not.toBeInTheDocument();
    expect(within(listbox).queryByText("BigQuery local")).not.toBeInTheDocument();
  });

  it("shows the aggregates that were not imported, with the reason, before closing", async () => {
    importModel.mockResolvedValue({
      model_id: "model-1",
      slug: "sales-model",
      display_name: "Sales Model",
      deployed_version_id: null,
      warnings: [
        {
          code: "model_import.aggregate_not_valid",
          severity: "warning",
          source: "model_import",
          element: "agg_1",
          action: "review",
          params: { aggregate: "agg_1", model: "Sales Model", reason: "gone" },
          detail: "Aggregate agg_1 was not imported: gone",
        },
      ],
    });
    const onImported = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ModelImportPanel projectId="project-1" onImported={onImported} />
      </QueryClientProvider>,
    );
    const user = userEvent.setup();
    await loadLegacyBundle();
    await user.click(await screen.findByRole("combobox"));
    await user.click(within(await screen.findByRole("listbox")).getByText("Postgres local"));
    await user.click(screen.getByRole("button", { name: "importDialog.importButton" }));

    const alerts = await screen.findByTestId("import-warning-alerts");
    expect(within(alerts).getByRole("alert")).toHaveAttribute("data-severity", "warning");
    // The dialog does not move on until the person has seen the list.
    expect(onImported).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "importDialog.close" }));
    expect(onImported).toHaveBeenCalledWith("model-1");
  });

  it.each([
    ["bigquery", "postgresql"],
    ["postgresql", null],
  ] as const)("treats a connection used by both a source and a target as source-constrained (snapshot %s, embedded %s)", async (sourceType, embeddedType) => {
    listConnections.mockResolvedValue([
      { id: "conn-sf", display_name: "Snowflake local", connection_type: "snowflake" },
    ]);
    renderPanel();
    const user = userEvent.setup();
    const file = new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: {
        data_sources: [{
          project_connection_id: "shared-1",
          display_name: "Shared source",
          source_type: sourceType,
        }],
        data_targets: [{
          project_connection_id: "shared-1",
          display_name: "Shared target",
          target_type: "postgresql",
        }],
      },
      // Older export shape: shared connection collapsed to the target role.
      connections_required: [{
        id: "shared-1", role: "target", display_name: "Shared",
        connection_type: embeddedType,
      }],
    })], "model.json", { type: "application/json" });
    await userEvent.upload(document.querySelector('input[type="file"]') as HTMLInputElement, file);
    await screen.findByText(/Shared \(postgresql\)/);

    await user.click(screen.getByRole("combobox"));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("importDialog.noCompatibleConn")).toBeInTheDocument();
    expect(within(listbox).queryByText("Snowflake local")).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.getByRole("button", { name: "importDialog.importButton" })).toBeDisabled();
    expect(importModel).not.toHaveBeenCalled();
  });

  it.each([
    ["bigquery", "postgresql"],
    ["postgresql", null],
  ] as const)("allows a compatible destination for a shared source/target connection and sends its authoritative metadata (snapshot %s, embedded %s)", async (sourceType, embeddedType) => {
    renderPanel();
    const user = userEvent.setup();
    const file = new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: {
        data_sources: [{
          project_connection_id: "shared-1",
          display_name: "Shared source",
          source_type: sourceType,
        }],
        data_targets: [{
          project_connection_id: "shared-1",
          display_name: "Shared target",
          target_type: "postgresql",
        }],
      },
      connections_required: [{
        id: "shared-1", role: "target", display_name: "Shared",
        connection_type: embeddedType,
      }],
    })], "model.json", { type: "application/json" });
    await userEvent.upload(document.querySelector('input[type="file"]') as HTMLInputElement, file);
    await screen.findByText(/Shared \(postgresql\)/);

    await user.click(screen.getByRole("combobox"));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("Postgres local")).toBeInTheDocument();
    expect(within(listbox).queryByText("BigQuery local")).not.toBeInTheDocument();
    await user.click(within(listbox).getByText("Postgres local"));
    await user.click(screen.getByRole("button", { name: "importDialog.importButton" }));

    await waitFor(() => expect(importModel).toHaveBeenCalledTimes(1));
    expect(importModel.mock.calls[0][1]).toMatchObject({
      connection_mapping: { "shared-1": "conn-pg" },
      connections_required: [expect.objectContaining({
        id: "shared-1", connection_type: embeddedType,
      })],
    });
  });

  const validSources = [{ project_connection_id: "source-1", source_type: "postgresql" }];
  const validStub = {
    id: "source-1", role: "source", display_name: "Sales", connection_type: "postgresql",
  };
  it.each([
    ["data_sources", {}],
    ["data_sources", [null]],
    ["data_targets", {}],
    ["data_targets", [null]],
    ["data_targets", [{}]],
    ["connections_required", [{ ...validStub, display_name: { name: "Sales" } }]],
    ["connections_required", [{ ...validStub, connection_type: {} }]],
    ["connections_required", [{ ...validStub, id: " " }]],
    ["connections_required", [{ ...validStub, role: "unknown" }]],
  ] as const)("refuses malformed %s (%j) and accepts a corrected file", async (collection, broken) => {
    renderPanel();
    const user = userEvent.setup();
    const exported = (name: string, invalid = false) => new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: {
        data_sources: validSources,
        ...(invalid && collection !== "connections_required" ? { [collection]: broken } : {}),
      },
      connections_required: invalid && collection === "connections_required" ? broken : [validStub],
    })], name, { type: "application/json" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const importButton = () => screen.queryByRole("button", { name: "importDialog.importButton" });

    await userEvent.upload(input, exported("first.json"));
    await user.click(await screen.findByRole("combobox"));
    await user.click(within(await screen.findByRole("listbox")).getByText("Postgres local"));
    expect(importButton()).not.toBeDisabled();

    await userEvent.upload(input, exported("broken.json", true));
    expect(await screen.findByText("importDialog.malformedCollection")).toBeInTheDocument();
    expect(importButton()).not.toBeInTheDocument();

    await userEvent.upload(input, exported("fixed.json"));
    await screen.findByText(/Sales \(postgresql\)/);
    expect(screen.queryByText("importDialog.malformedCollection")).not.toBeInTheDocument();
    expect(importButton()).toBeDisabled();
    await user.click(screen.getByRole("combobox"));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).queryByText("BigQuery local")).not.toBeInTheDocument();
    await user.click(within(listbox).getByText("Postgres local"));
    expect(importButton()).not.toBeDisabled();
    expect(importModel).not.toHaveBeenCalled();
  });

  it("offers all destinations for storage and a generic legacy source with no authoritative connector", async () => {
    renderPanel();
    const user = userEvent.setup();
    const file = new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: {
        data_sources: [{ project_connection_id: "source-1", source_type: "jdbc" }],
        data_targets: [{ project_connection_id: "target-1", target_type: "postgresql" }],
      },
      connections_required: [{ ...validStub, connection_type: null }],
    })], "legacy.json", { type: "application/json" });
    await user.upload(document.querySelector('input[type="file"]') as HTMLInputElement, file);
    const choices = await screen.findAllByRole("combobox");
    expect(choices).toHaveLength(2);
    for (const choice of choices) {
      await user.click(choice);
      const list = within(await screen.findByRole("listbox"));
      expect(list.getByText("Postgres local")).toBeInTheDocument();
      await user.click(list.getByText("BigQuery local"));
    }
    expect(screen.getByRole("button", { name: "importDialog.importButton" })).toBeEnabled();
  });

  it("refuses conflicting connector requirements on the same source without an authoritative type", async () => {
    renderPanel();
    const file = new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: { data_sources: [...validSources, { ...validSources[0], source_type: "bigquery" }] },
      connections_required: [{ ...validStub, connection_type: null }],
    })], "conflict.json", { type: "application/json" });
    await userEvent.upload(document.querySelector('input[type="file"]') as HTMLInputElement, file);
    expect(await screen.findByText("importDialog.malformedCollection")).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("clears an old mapping when a replacement export changes the connector type", async () => {
    renderPanel();
    const user = userEvent.setup();
    const first = new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: {
        data_sources: [{
          project_connection_id: "source-1", display_name: "Sales", source_type: "postgresql",
        }],
        data_targets: [],
      },
      connections_required: [{
        id: "source-1", role: "source", display_name: "Sales", connection_type: "postgresql",
      }],
    })], "first.json", { type: "application/json" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await userEvent.upload(input, first);
    await screen.findByText(/Sales \(postgresql\)/);
    await user.click(screen.getByRole("combobox"));
    let listbox = await screen.findByRole("listbox");
    await user.click(within(listbox).getByText("Postgres local"));
    expect(screen.getByRole("button", { name: "importDialog.importButton" })).not.toBeDisabled();

    const replacement = new File([JSON.stringify({
      ...legacyBundle(),
      snapshot: {
        data_sources: [{
          project_connection_id: "source-1", display_name: "Sales", source_type: "bigquery",
        }],
        data_targets: [],
      },
      connections_required: [{
        id: "source-1", role: "source", display_name: "Sales", connection_type: "bigquery",
      }],
    })], "replacement.json", { type: "application/json" });
    await userEvent.upload(input, replacement);
    await screen.findByText(/Sales \(bigquery\)/);
    expect(screen.getByRole("button", { name: "importDialog.importButton" })).toBeDisabled();

    await user.click(screen.getByRole("combobox"));
    listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("BigQuery local")).toBeInTheDocument();
    expect(within(listbox).queryByText("Postgres local")).not.toBeInTheDocument();
    await user.click(within(listbox).getByText("BigQuery local"));
    await user.click(screen.getByRole("button", { name: "importDialog.importButton" }));
    await waitFor(() => expect(importModel).toHaveBeenCalledTimes(1));
    expect(importModel.mock.calls[0][1]).toMatchObject({
      connection_mapping: { "source-1": "conn-bq" },
    });
  });
});
