import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as helpers from "../helpers";
import ProjectImportPanel from "./ProjectImportPanel";
import type {
  ProjectImportPlan,
  ProjectImportResponse,
} from "../../../api/importExportApi";

// --- Module mocks -----------------------------------------------------------

vi.mock("../../../api/importExportApi", () => ({
  projectImportExportApi: {
    importProject: vi.fn(),
    planImportConnections: vi.fn(),
  },
}));

const mockState = vi.hoisted(() => ({
  connections: [] as Array<{ id: string; display_name: string; connection_type: string }>,
}));

vi.mock("../../../api/hooks", () => ({
  useProjects: () => ({ data: [
    { id: "proj-1", slug: "acme", display_name: "Acme" },
    { id: "proj-2", slug: "acme-b", display_name: "Other" },
  ] }),
  useConnections: () => ({ data: mockState.connections }),
}));

const confirmReplace = vi.hoisted(() => vi.fn());
vi.mock("../../Confirm", () => ({
  useConfirm: () => confirmReplace,
}));

import { projectImportExportApi } from "../../../api/importExportApi";

const mockImport = projectImportExportApi.importProject as ReturnType<typeof vi.fn>;
const mockPlanConnections = projectImportExportApi.planImportConnections as ReturnType<typeof vi.fn>;

// --- Fixtures ---------------------------------------------------------------

function bundle() {
  return {
    schema_version: 1,
    export_format: "tessallite-project/v1",
    exported_at: "2026-01-01T00:00:00Z",
    exported_from: {},
    credentials_included: false,
    credentials_envelope: null,
    included_sections: ["connections", "project_settings"],
    project_settings: [],
    project: { slug: "acme", display_name: "Acme", is_active: true },
    connections: [],
    models: [{ model: { slug: "sales" } }, { model: { slug: "hr" } }],
  };
}

function replacePlan(): ProjectImportPlan {
  return {
    mode: "replace",
    target_project_id: "proj-1",
    target_project_slug: "acme",
    target_project_display_name: "Acme",
    target_project_exists: true,
    will_create_project: false,
    will_replace_project: true,
    delete_counts: { models: 2, project_settings: 5 },
    model_cascade_counts: {
      per_model: [
        {
          model_id: "m-1",
          slug: "sales",
          display_name: "Sales",
          counts: {
            aggregates: 1,
            pockets: 2,
            query_logs: 1,
            query_miss_logs: 10,
            route_logs: 50,
          },
        },
      ],
      totals: {
        aggregates: 1,
        pockets: 2,
        query_logs: 1,
        query_miss_logs: 10,
        route_logs: 50,
      },
    },
    incoming_counts: { models: 2, connections: 0, project_settings: 5 },
    connection_actions: [],
    model_slugs: ["sales", "hr"],
    post_import_actions: [],
    warnings: [],
  };
}

type ExportedConnection = { id: string; display_name: string; connection_type: string };

function connectionPlan(connections: ExportedConnection[], sources: string[]) {
  return {
    connection_actions: connections.map((c) => ({
      export_connection_id: c.id,
      display_name: c.display_name,
      connection_type: c.connection_type,
      is_source: sources.includes(c.id),
      action: "requires_mapping",
      target_connection_id: null,
    })),
  };
}

function mappedPlan(connections: ExportedConnection[], sources: string[], mapping: Record<string, string>) {
  const plan = replacePlan();
  plan.connection_actions = connectionPlan(connections, sources).connection_actions.map((a) => ({
    ...a, action: "use_mapping", target_connection_id: mapping[a.export_connection_id],
  }));
  return planResponse(plan);
}

// The complete preview runs the import, so it refuses an unmatched connection
// of a credentialless bundle until a mapping names its destination.
function previewLikeTheServer(connections: ExportedConnection[], sources: string[]) {
  return async (request: { connection_mapping?: Record<string, string> | null }) => {
    const mapping = request.connection_mapping ?? {};
    const missing = connections.find((c) => !mapping[c.id]);
    if (missing) {
      throw new Error(
        `Connection '${missing.display_name}' (${missing.connection_type}) has no match in target ` +
        `and bundle has no credentials to create it. Provide a connection_mapping entry for id=${missing.id}.`,
      );
    }
    return mappedPlan(connections, sources, mapping);
  };
}

function planResponse(plan: ProjectImportPlan): ProjectImportResponse {
  return {
    project_id: null,
    project_slug: plan.target_project_slug,
    id_map: {},
    models_imported: 0,
    models_requiring_deploy: [],
    post_import_actions: plan.post_import_actions,
    warnings: plan.warnings,
    dry_run: true,
    plan,
  };
}

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ProjectImportPanel />
    </QueryClientProvider>,
  );
}

async function loadBundle(payload: unknown = bundle()) {
  const file = new File([JSON.stringify(payload)], "acme.json", {
    type: "application/json",
  });
  const input = document.querySelector(
    'input[type="file"]',
  ) as HTMLInputElement;
  await userEvent.upload(input, file);
  await screen.findByText(/Bundle summary/i);
}

beforeEach(() => {
  mockImport.mockReset();
  mockPlanConnections.mockReset().mockResolvedValue({ connection_actions: [] });
  mockState.connections = [];
  confirmReplace.mockReset().mockResolvedValue(true);
});

describe("ProjectImportPanel dry-run plan", () => {
  it.each(["success", "failure"])(
    "ignores late file read %s after a newer replacement preview",
    async (outcome) => {
      let finish!: (value: string) => void;
      let fail!: (error: Error) => void;
      const pending = new Promise<string>((resolve, reject) => {
        finish = resolve;
        fail = reject;
      });
      const reader = vi.spyOn(helpers, "readFileAsText").mockReturnValueOnce(pending);
      mockImport.mockResolvedValue(planResponse(replacePlan()));
      renderPanel();
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      await userEvent.upload(input, new File(["old"], "old.json", { type: "application/json" }));
      reader.mockRestore();
      await loadBundle();
      await userEvent.click(screen.getByRole("radio", { name: /Replace existing project/i }));
      await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
      await screen.findByText("Import plan");

      await act(async () => {
        if (outcome === "failure") fail(new Error("Old read failed"));
        else finish(JSON.stringify({ ...bundle(), project: { slug: "old", display_name: "Old" }, models: [] }));
        await pending.catch(() => undefined);
      });
      expect(screen.queryByText("Old read failed")).not.toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Import" }));
      await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(2));
      expect(mockImport.mock.calls[0][0]).toMatchObject({
        bundle: bundle(), project_slug: "acme", mode: "replace", dry_run: true,
      });
      expect(mockImport.mock.calls[1][0]).toEqual({ ...mockImport.mock.calls[0][0], dry_run: false });
    },
  );

  it("cancels a pending replacement when the destination changes", async () => {
    let accept!: (value: boolean) => void;
    const pending = new Promise<boolean>((resolve) => { accept = resolve; });
    confirmReplace.mockReturnValueOnce(pending);
    mockImport.mockResolvedValue(planResponse(replacePlan()));
    renderPanel();
    await loadBundle();
    await userEvent.click(screen.getByRole("radio", { name: /Replace existing project/i }));
    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    await screen.findByText("Import plan");
    await userEvent.click(screen.getByRole("button", { name: "Import" }));
    expect(confirmReplace).toHaveBeenCalledOnce();
    await userEvent.type(screen.getByLabelText("Project slug"), "copy");
    await act(async () => { accept(true); await pending; });
    expect(mockImport).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();
  });

  it("shows the plan with cascade volume before the import can be confirmed", async () => {
    const plan = replacePlan();
    plan.incoming_counts.llm_configs = 2;
    plan.delete_counts.agent_webhook_dlq = 1;
    plan.connection_actions = [{
      export_connection_id: "source-1",
      is_source: true,
      display_name: "Sales source",
      connection_type: "postgresql",
      action: "requires_mapping",
      target_connection_id: null,
    }];
    mockImport.mockResolvedValueOnce(planResponse(plan));
    renderPanel();
    await loadBundle();

    // Import is blocked until the plan has been previewed.
    const importBtn = screen.getByRole("button", { name: "Import" });
    expect(importBtn).toBeDisabled();
    expect(
      screen.getByText(/Preview the plan to review/i),
    ).toBeInTheDocument();

    // Run the dry-run preview.
    await userEvent.click(
      screen.getByRole("button", { name: "Preview plan" }),
    );

    // The dry-run call must carry dry_run=true.
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(1));
    expect(mockImport.mock.calls[0][0]).toMatchObject({ dry_run: true });

    // Plan is rendered before confirm: title + cascade blast radius.
    expect(await screen.findByText("Import plan")).toBeInTheDocument();
    expect(
      screen.getByText(/Dependent objects removed/i),
    ).toBeInTheDocument();
    // Cascade totals (aggregates/pockets/logs) are surfaced.
    expect(
      screen.getByText(/Totals: 1 aggregate, 2 pockets, 1 query log, 10 miss logs, 50 route logs/i),
    ).toBeInTheDocument();
    // Per-model cascade line (logs = 1 + 10 + 50 = 61).
    expect(screen.getByText(/Sales: 1 aggregate, 2 pockets, 61 log rows/i)).toBeInTheDocument();
    expect(screen.getByText("Language model configurations: 2")).toBeVisible();
    expect(screen.getByText("Undelivered assistant webhook events: 1")).toBeVisible();
    expect(screen.getByText("Sales source: Choose an existing connection")).toBeVisible();

    // Now the import button is enabled.
    expect(
      screen.getByRole("button", { name: "Import" }),
    ).not.toBeDisabled();
  });

  // F-020-05 / G-020-02: persona slug overrides are enumerated from the bundle
  // and sent to the API (the SPA never exposed them before).
  it("requires acknowledgement of a Git credential reset before import", async () => {
    const plan = replacePlan();
    plan.warnings = [{ code: "project_import.git_credentials_reset", severity: "warning",
      source: "project_import", action: "configure", element: null, params: {}, detail: "Git token removed" }];
    mockImport.mockResolvedValue(planResponse(plan));
    renderPanel();
    await loadBundle({ ...bundle(), credentials_included: true });
    await userEvent.type(screen.getByLabelText("Passphrase"), "example");
    await userEvent.click(screen.getByRole("radio", { name: /Replace existing project/i }));
    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    const acknowledgement = await screen.findByRole("checkbox", { name: /destination Git access token/i });
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();
    await userEvent.click(acknowledgement);
    await userEvent.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(2));
    expect(mockImport.mock.calls[0][0]).toMatchObject({ dry_run: true, passphrase: "example" });
    expect(mockImport.mock.calls[1][0]).toMatchObject({
      dry_run: false, passphrase: "example", acknowledge_git_credential_reset: true,
    });
  });

  it("enumerates persona slugs and sends persona_slugs on preview", async () => {
    mockImport.mockResolvedValueOnce(planResponse(replacePlan()));
    renderPanel();
    const withPersona = {
      ...bundle(),
      models: [{ model: { slug: "sales" }, personas: [{ slug: "analyst" }] }],
    };
    const file = new File([JSON.stringify(withPersona)], "acme.json", {
      type: "application/json",
    });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await userEvent.upload(input, file);
    await screen.findByText(/Bundle summary/i);

    // The persona override field is reachable.
    await userEvent.click(
      screen.getByRole("button", { name: /Show persona slug overrides/i }),
    );
    expect(screen.getByLabelText(/Persona: analyst/i)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(1));
    expect(mockImport.mock.calls[0][0]).toMatchObject({
      persona_slugs: { analyst: "analyst" },
    });
  });

  it.each(["destination", "connection"])("discards a pending preview after a %s change", async (change) => {
    let finish!: (response: ProjectImportResponse) => void;
    mockImport.mockReturnValueOnce(new Promise<ProjectImportResponse>((resolve) => { finish = resolve; }));
    renderPanel();
    mockState.connections = [
      { id: "a", display_name: "First", connection_type: "postgres" },
      { id: "b", display_name: "Second", connection_type: "postgres" },
    ];
    const exported = [{ id: "src", display_name: "Source", connection_type: "postgres" }];
    // The planner names the connection; the choice appears once it answers.
    mockPlanConnections.mockResolvedValue(connectionPlan(exported, ["src"]));
    await loadBundle({ ...bundle(), connections: exported });
    await userEvent.click(screen.getByRole("radio", { name: /Replace existing project/i }));
    const selectConnection = async (name: RegExp) => {
      await userEvent.click(await screen.findByRole("combobox"));
      await userEvent.click(await screen.findByRole("option", { name }));
    };
    if (change === "connection") await selectConnection(/First/);
    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(1));
    if (change === "destination") {
      await userEvent.type(screen.getByLabelText("Project slug"), "-b");
    } else {
      await selectConnection(/Second/);
    }
    finish(planResponse(replacePlan()));
    const retry = await screen.findByRole("button", { name: "Preview plan" });
    expect(screen.queryByText("Import plan")).not.toBeInTheDocument();
    const submit = screen.getByRole("button", { name: "Import" });
    expect(submit).toBeDisabled();
    expect(mockImport).toHaveBeenCalledTimes(1);

    const slug = change === "destination" ? "acme-b" : "acme";
    const mapping = change === "connection" ? { src: "b" } : null;
    // The server's plan names the exported connections and how each resolves.
    const next = mapping ? mappedPlan(exported, ["src"], mapping) : planResponse(replacePlan());
    next.plan!.target_project_slug = slug;
    mockImport.mockResolvedValue(next);
    await userEvent.click(retry);
    await screen.findByText("Import plan");
    const request = mockImport.mock.calls[1][0];
    expect(request).toMatchObject({ dry_run: true, mode: "replace", project_slug: slug,
      connection_mapping: mapping });
    await userEvent.click(submit);
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(3));
    expect(confirmReplace).toHaveBeenCalledOnce();
    expect(mockImport.mock.calls[2][0]).toEqual({ ...request, dry_run: false });
  });

  it("rejects confirmation for a superseded replacement", async () => {
    let accept!: (value: boolean) => void;
    confirmReplace.mockReturnValueOnce(new Promise<boolean>((resolve) => { accept = resolve; }));
    mockImport.mockResolvedValue(planResponse(replacePlan()));
    renderPanel();
    await loadBundle();
    await userEvent.click(screen.getByRole("radio", { name: /Replace existing project/i }));
    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    await screen.findByText("Import plan");
    await userEvent.click(screen.getByRole("button", { name: "Import" }));
    await userEvent.type(screen.getByLabelText("Project slug"), "-b");
    accept(true);
    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    await screen.findByText("Import plan");
    expect(mockImport.mock.calls.map(([request]) => request.dry_run)).toEqual([true, true]);
  });

  it("requires a fresh preview when the passphrase changes during a request", async () => {
    let finishPreview!: (response: ProjectImportResponse) => void;
    const firstPreview = new Promise<ProjectImportResponse>((resolve) => {
      finishPreview = resolve;
    });
    const response = planResponse(replacePlan());
    mockImport.mockReturnValueOnce(firstPreview).mockResolvedValueOnce(response);
    renderPanel();
    await loadBundle({
      ...bundle(),
      credentials_included: true,
      credentials_envelope: { ciphertext: "x" },
    });

    const preview = screen.getByRole("button", { name: "Preview plan" });
    expect(preview).toBeDisabled();
    const passphrase = screen.getByLabelText("Passphrase");
    await userEvent.type(passphrase, "first passphrase");
    expect(preview).not.toBeDisabled();

    await userEvent.click(preview);
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(1));
    expect(mockImport.mock.calls[0][0]).toMatchObject({
      dry_run: true,
      passphrase: "first passphrase",
    });

    await userEvent.clear(passphrase);
    await userEvent.type(passphrase, "updated passphrase");
    await act(async () => {
      finishPreview(response);
      await firstPreview;
    });

    expect(await screen.findByRole("button", { name: "Preview plan" })).toBeEnabled();
    expect(screen.queryByText("Import plan")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();

    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    expect(await screen.findByText("Import plan")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import" })).toBeEnabled();
    expect(mockImport.mock.calls[1][0]).toMatchObject({
      dry_run: true,
      passphrase: "updated passphrase",
    });
  });

  it("shows the preview refusal when the uploaded section list is malformed", async () => {
    const message = "included_sections must be a list of section names";
    mockImport.mockRejectedValueOnce(new Error(message));
    renderPanel();
    await loadBundle({ ...bundle(), included_sections: "connections" });

    await userEvent.click(screen.getByRole("button", { name: "Preview plan" }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();
  });

  it("invalidates the plan when the import mode changes, forcing a re-preview", async () => {
    mockImport.mockResolvedValueOnce(planResponse(replacePlan()));
    renderPanel();
    await loadBundle();

    await userEvent.click(
      screen.getByRole("button", { name: "Preview plan" }),
    );
    expect(await screen.findByText("Import plan")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Import" }),
    ).not.toBeDisabled();

    // Switch to replace -> plan invalidated, import disabled again.
    await userEvent.click(screen.getByRole("radio", { name: /Replace/i }));
    await waitFor(() =>
      expect(screen.queryByText("Import plan")).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();
  });

  it("clears a stale connection mapping when a replacement bundle changes the connector type", async () => {
    mockState.connections = [
      { id: "t-pg", display_name: "PG target", connection_type: "postgresql" },
      { id: "t-sf", display_name: "SF target", connection_type: "snowflake" },
    ];
    renderPanel();
    const user = userEvent.setup();
    const firstBundle = {
      ...bundle(),
      connections: [{
        id: "c1", display_name: "Sales", connection_type: "postgresql", config: {},
      }],
      models: [{
        model: { slug: "sales" },
        data_sources: [{ id: "ds-1", project_connection_id: "c1" }],
      }],
    };
    mockPlanConnections.mockResolvedValueOnce(connectionPlan(firstBundle.connections, ["c1"]));
    let input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await userEvent.upload(input, new File([JSON.stringify(firstBundle)], "first.json", {
      type: "application/json",
    }));
    await screen.findByText(/Bundle summary/i);
    await user.click(screen.getByRole("radio", { name: /Replace existing project/i }));
    await user.click(await screen.findByRole("combobox"));
    let listbox = await screen.findByRole("listbox");
    await user.click(within(listbox).getByText("PG target (postgresql)"));

    let finishPreview!: (response: ProjectImportResponse) => void;
    mockImport.mockReturnValueOnce(new Promise<ProjectImportResponse>((resolve) => {
      finishPreview = resolve;
    }));
    await user.click(screen.getByRole("button", { name: "Preview plan" }));

    const replacementBundle = {
      ...firstBundle,
      connections: [{
        id: "c1", display_name: "Sales", connection_type: "snowflake", config: {},
      }],
    };
    mockPlanConnections.mockResolvedValue(connectionPlan(replacementBundle.connections, ["c1"]));
    mockImport.mockImplementation(previewLikeTheServer(replacementBundle.connections, ["c1"]));
    input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await userEvent.upload(input, new File([JSON.stringify(replacementBundle)], "next.json", {
      type: "application/json",
    }));
    await screen.findByText("Sales (snowflake)");
    // The late preview of the previous file changes neither the plan nor the roles.
    await act(async () => {
      finishPreview(mappedPlan(firstBundle.connections, ["c1"], { c1: "t-pg" }));
    });
    await screen.findByRole("button", { name: "Preview plan" });
    expect(screen.getByText("Sales (snowflake)")).toBeInTheDocument();
    expect(screen.queryByText("Sales (postgresql)")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Preview plan" }));
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(2));
    expect(mockImport.mock.calls[1][0]).toMatchObject({
      dry_run: true,
      connection_mapping: null,
    });
    // The replacement bundle offers only the same connector type.
    await user.click(screen.getByRole("combobox"));
    listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("SF target (snowflake)")).toBeInTheDocument();
    expect(within(listbox).queryByText("PG target (postgresql)")).not.toBeInTheDocument();
  });
  it("keeps a source on its connector and lets a storage-only connection map to any connector", async () => {
    mockState.connections = [
      { id: "t-pg", display_name: "PG target", connection_type: "postgresql" },
      { id: "t-sf", display_name: "SF target", connection_type: "snowflake" },
    ];
    renderPanel();
    const user = userEvent.setup();
    const src = crypto.randomUUID();
    const store = crypto.randomUUID();
    const both = crypto.randomUUID();
    const model = { id: crypto.randomUUID(), slug: "sales", display_name: "Sales" };
    const roles = {
      ...bundle(),
      schema_version: 2,
      connections: [
        { id: src, display_name: "Sales source", connection_type: "postgresql", config: {} },
        { id: store, display_name: "Storage only", connection_type: "snowflake", config: {} },
        { id: both, display_name: "Shared", connection_type: "snowflake", config: {} },
      ],
      models: [{
        schema_version: 18, model,
        data_sources: [{ id: crypto.randomUUID(), project_connection_id: src, source_type: "postgresql", display_name: "Sales", config: {} }],
        data_targets: [
          { id: crypto.randomUUID(), target_type: "snowflake", display_name: "Storage", config: {}, project_connection_id: store },
          { id: crypto.randomUUID(), target_type: "snowflake", display_name: "Shared", config: {}, project_connection_id: both },
        ],
        // "both" reads data only in a carried earlier version.
        model_versions: [{
          id: crypto.randomUUID(), version_number: 1, created_by: "fixture",
          snapshot_json: {
            schema_version: 18, model,
            data_sources: [{
              id: crypto.randomUUID(), project_connection_id: both,
              source_type: "snowflake", display_name: "Historical", config: {},
            }],
          },
        }, {
          id: crypto.randomUUID(), version_number: 2, created_by: "fixture",
          snapshot_json: {
            data_sources: [{ id: crypto.randomUUID(), project_connection_id: store }],
          },
        }],
      }],
    };
    mockPlanConnections.mockResolvedValue(connectionPlan(roles.connections, [src, both]));
    mockImport.mockImplementation(previewLikeTheServer(roles.connections, [src, both]));
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await userEvent.upload(input, new File([JSON.stringify(roles)], "roles.json", {
      type: "application/json",
    }));
    await screen.findByText(/Bundle summary/i);
    await user.click(screen.getByRole("radio", { name: /Replace existing project/i }));

    await screen.findByText("Storage only (snowflake)");
    const offered = async (index: number) => {
      await user.click(screen.getAllByRole("combobox")[index]);
      const listbox = await screen.findByRole("listbox");
      const names = within(listbox).getAllByRole("option").map((o) => o.textContent);
      return { listbox, names };
    };

    let menu = await offered(0);
    expect(menu.names).toEqual(["PG target (postgresql)"]);
    await user.click(within(menu.listbox).getByText("PG target (postgresql)"));

    menu = await offered(1);
    expect(menu.names).toEqual(["PG target (postgresql)", "SF target (snowflake)"]);
    await user.click(within(menu.listbox).getByText("PG target (postgresql)"));

    menu = await offered(2);
    expect(menu.names).toEqual(["SF target (snowflake)"]);
    await user.click(within(menu.listbox).getByText("SF target (snowflake)"));

    await user.click(screen.getByRole("button", { name: "Preview plan" }));
    await screen.findByText("Import plan");
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(2));
    expect(mockImport.mock.calls[1][0]).toMatchObject({
      dry_run: false,
      connection_mapping: { [src]: "t-pg", [store]: "t-pg", [both]: "t-sf" },
    });
  });

  const production = { id: "c-prod", display_name: "Sales production", connection_type: "postgresql" };
  function productionBundle(extra: Record<string, unknown> = {}) {
    return {
      ...bundle(),
      connections: [{ ...production, config: {} }],
      models: [{ model: { slug: "sales" }, data_sources: [{ id: "ds-1", project_connection_id: production.id }] }],
      ...extra,
    };
  }

  it("maps an unmatched credentialless source before the complete preview can succeed", async () => {
    mockState.connections = [
      { id: "t-staging", display_name: "Sales staging", connection_type: "postgresql" },
      { id: "t-sf", display_name: "SF target", connection_type: "snowflake" },
    ];
    mockPlanConnections.mockResolvedValue(connectionPlan([production], [production.id]));
    mockImport.mockImplementation(previewLikeTheServer([production], [production.id]));
    renderPanel();
    const user = userEvent.setup();
    await loadBundle(productionBundle());
    await user.click(screen.getByRole("radio", { name: /Replace existing project/i }));

    await screen.findByText("Sales production (postgresql)");
    expect(mockPlanConnections).toHaveBeenCalledWith({
      bundle: productionBundle(), mode: "replace", project_slug: "acme",
    });
    expect(mockImport).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Preview plan" }));
    expect(await screen.findByText(/Provide a connection_mapping entry for id=c-prod/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();

    await user.click(screen.getByRole("combobox"));
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getAllByRole("option").map((o) => o.textContent))
      .toEqual(["Sales staging (postgresql)"]);
    await user.click(within(listbox).getByText("Sales staging (postgresql)"));
    expect(screen.getByRole("button", { name: "Import" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Preview plan" }));
    await screen.findByText("Import plan");
    expect(mockImport.mock.calls[1][0]).toMatchObject({
      dry_run: true, connection_mapping: { [production.id]: "t-staging" },
    });
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(mockImport).toHaveBeenCalledTimes(3));
    expect(mockImport.mock.calls[2][0]).toMatchObject({
      dry_run: false, connection_mapping: { [production.id]: "t-staging" },
    });
  });

  it("offers mappings for a credential-bearing bundle before its passphrase is entered", async () => {
    mockState.connections = [
      { id: "t-staging", display_name: "Sales staging", connection_type: "postgresql" },
    ];
    mockPlanConnections.mockResolvedValue(connectionPlan([production], [production.id]));
    mockImport.mockImplementation(previewLikeTheServer([production], [production.id]));
    renderPanel();
    const user = userEvent.setup();
    await loadBundle(productionBundle({
      credentials_included: true, credentials_envelope: { ciphertext: "x" },
    }));
    await user.click(screen.getByRole("radio", { name: /Replace existing project/i }));

    await screen.findByText("Sales production (postgresql)");
    expect(mockPlanConnections.mock.calls[0][0]).not.toHaveProperty("passphrase");
    expect(mockImport).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Preview plan" })).toBeDisabled();

    await user.click(screen.getByRole("combobox"));
    await user.click(within(await screen.findByRole("listbox")).getByText("Sales staging (postgresql)"));
    await user.type(screen.getByLabelText("Passphrase"), "export passphrase");
    await user.click(screen.getByRole("button", { name: "Preview plan" }));
    await screen.findByText("Import plan");
    expect(mockImport.mock.calls[0][0]).toMatchObject({
      dry_run: true,
      passphrase: "export passphrase",
      connection_mapping: { [production.id]: "t-staging" },
    });
  });
});
