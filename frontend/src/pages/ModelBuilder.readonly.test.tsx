import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nContext } from "../i18n";
import en from "../i18n";
import { ConfirmProvider } from "../components/Confirm";
import { useModelEditorStore } from "../store/useModelEditorStore";
import { useBuilderStore } from "../store/builderStore";
import { versionsApi } from "../api/versionsApi";
import { queryClient } from "../api/queryClient";
import { modelsApi } from "../api/client";
import Explorer from "./Explorer";
import { ModelToolbarActions } from "./ModelBuilder";

function renderToolbar(readOnly: boolean, isDeployed = false, qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <ConfirmProvider>
            <ModelToolbarActions
              projectId="project-1"
              projectSlug="project"
              modelId="model-1"
              isDeployed={isDeployed}
              lastDeployedAt={null}
              readOnly={readOnly}
            />
          </ConfirmProvider>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

function savedVersions(...items: Array<number | { version_number: number; snapshot_unavailable: boolean }>) {
  return vi.spyOn(versionsApi, "list").mockResolvedValue(items.map((item) => {
    const version = typeof item === "number" ? { version_number: item } : item;
    return { id: `version-${version.version_number}`, ...version } as never;
  }));
}

describe("ModelBuilder read-only toolbar controls (Bug-5966)", () => {
  beforeEach(() => {
    savedVersions(2);
    useModelEditorStore.getState().clearModel();
    useModelEditorStore.getState().setModel({
      modelId: "model-1",
      lastSavedVersion: 2,
      deployedVersion: null,
      lastDeployedAt: null,
    });
    useModelEditorStore.getState().markDirty();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([null, 2])("returns to Explorer with the new save when the deployed version was %s", async (live) => {
    const qc = new QueryClient({ defaultOptions: queryClient.getDefaultOptions() });
    const project = { id: "project-1", slug: "project", display_name: "Project", is_active: true };
    const model = { id: "model-1", display_name: "Sales", slug: "sales", caller_can_author: true,
      deployed_version_id: live ? "version-2" : null, deployed_version_number: live, last_saved_version_number: 2 };
    qc.setQueryData(["projects"], [project]);
    qc.setQueryData(["tenant", "me"], { display_name: "Tenant" });
    qc.setQueryData(["agent-config", project.id], {});
    qc.setQueryData(["favourite-models", project.id], { model_ids: [] });
    const list = ["models", project.id];
    const detail = [...list, model.id, "principal"];
    qc.setQueryData(list, [model]);
    qc.setQueryData(detail, model);
    qc.setQueryData([...list, model.id], model);
    vi.spyOn(modelsApi, "get").mockResolvedValue({ ...model, last_saved_version_number: 3 } as never);
    // Keep the undeployed card stale through the click. The version list
    // must still select v3, even if the card refresh is slow.
    const refreshed = Promise.withResolvers<Awaited<ReturnType<typeof modelsApi.list>>>();
    vi.spyOn(modelsApi, "list").mockReturnValue(refreshed.promise);
    vi.spyOn(versionsApi, "create").mockResolvedValue({ version_number: 3, id: "version-3" } as never);
    const deploy = vi.spyOn(versionsApi, "deploy").mockResolvedValue({} as never);
    const builder = renderToolbar(false, !!live, qc);
    await userEvent.click(screen.getByTestId("btn-save"));
    await userEvent.click(await screen.findByTestId("save-version-confirm"));
    await waitFor(() => expect(useModelEditorStore.getState().lastSavedVersion).toBe(3));
    expect(qc.getQueryState(detail)?.isInvalidated).toBe(true);
    builder.unmount();
    savedVersions(2, 3);
    render(<MemoryRouter><QueryClientProvider client={qc}><I18nContext.Provider value={en}>
      <ConfirmProvider><Explorer /></ConfirmProvider>
    </I18nContext.Provider></QueryClientProvider></MemoryRouter>);
    const completeRefresh = () => refreshed.resolve([{ ...model, last_saved_version_number: 3 }] as never);
    if (live) {
      expect(await screen.findByLabelText("Undeploy Sales")).toBeEnabled();
      completeRefresh();
    }
    await userEvent.click(await screen.findByLabelText("Deploy Sales"));
    await userEvent.click(await screen.findByRole("button", { name: live ? "Deploy v3" : en["explorer.deploy"] }));
    await waitFor(() => expect(deploy).toHaveBeenCalledWith(project.id, model.id, "version-3"));
    if (!live) completeRefresh();
  });

  it("disables Save and hides Deploy in read-only mode", () => {
    renderToolbar(true, false);

    expect(screen.getByTestId("btn-save")).toBeDisabled();
    expect(screen.queryByTestId("btn-deploy")).not.toBeInTheDocument();
  });

  it("keeps Deploy disabled for a modeller with unsaved edits", () => {
    renderToolbar(false);
    expect(screen.getByTestId("btn-deploy")).toBeDisabled();
  });

  it("disables undeploy in read-only mode", () => {
    useModelEditorStore.getState().markClean({
      lastSavedVersion: 2,
      deployedVersion: 2,
    });

    renderToolbar(true, true);

    expect(screen.getByTestId("btn-undeploy")).toBeDisabled();
  });

  it("renders the structured refusal without marking the editor deployed", async () => {
    vi.spyOn(versionsApi, "deploy").mockRejectedValue({
      response: {
        data: {
          detail: {
            code: "JOIN_POPULATION_BLOCKED",
            message: "deployment refused",
            threshold: 0.15,
            joins: [
              {
                join_id: "join-1",
                join_label: "Fact.customer_id ↔ Customer.id",
                population_participation: "undeclared",
                status: "BLOCKED",
                row_effect_ratio: 0.2,
                reason: "measured row effect exceeds threshold",
              },
              {
                join_id: "join-2",
                join_label: "Fact.region_id ↔ Region.id",
                population_participation: "enrichment_only",
                status: "BLOCKED",
                row_effect_ratio: 0.18,
                reason: "filtering enrichment effect exceeds threshold",
              },
            ],
          },
        },
      },
    });
    useModelEditorStore.getState().markClean({
      lastSavedVersion: 2,
      deployedVersion: null,
    });

    renderToolbar(false, false);
    await userEvent.click(screen.getByTestId("btn-deploy"));
    await userEvent.click(await screen.findByRole("button", { name: "Deploy v2" }));
    // Bug-6206: the toolbar deploy now confirms first; wait for the dialog to close.
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());

    await waitFor(() =>
      expect(screen.getByTestId("join-population-blocked-notice")).toBeInTheDocument(),
    );
    expect(screen.getByText("Fact.customer_id ↔ Customer.id")).toBeInTheDocument();
    expect(screen.getByText("Fact.region_id ↔ Region.id")).toBeInTheDocument();
    expect(useModelEditorStore.getState().deployedVersion).toBeNull();
    expect(useBuilderStore.getState().activePanel).not.toBe("joins");

    await userEvent.click(screen.getByRole("button", { name: "Open Joins" }));
    expect(useBuilderStore.getState().activePanel).toBe("joins");
  });
});

describe("ModelBuilder toolbar deploy confirmation (Bug-6206)", () => {
  beforeEach(() => {
    savedVersions(3);
    useModelEditorStore.getState().clearModel();
    useModelEditorStore.getState().setModel({
      modelId: "model-1",
      lastSavedVersion: 3,
      deployedVersion: null,
      lastDeployedAt: null,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("asks before deploying and does nothing when cancelled", async () => {
    const deploy = vi.spyOn(versionsApi, "deploy").mockResolvedValue({
      last_deployed_at: "2026-09-29T00:00:00Z",
    } as never);

    renderToolbar(false, false);
    await userEvent.click(screen.getByTestId("btn-deploy"));

    expect(await screen.findByText("Deploy this version?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "BI tools, the scheduler, and the optimizer will switch to version v3 immediately.",
      ),
    ).toBeInTheDocument();
    expect(deploy).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(deploy).not.toHaveBeenCalled();
  });

  it("stops deployment when the draft becomes invalid during confirmation", async () => {
    const deploy = vi.spyOn(versionsApi, "deploy").mockResolvedValue({} as never);
    renderToolbar(false, false);
    await userEvent.click(screen.getByTestId("btn-deploy"));
    const confirm = await screen.findByRole("button", { name: "Deploy v3" });
    act(() => useModelEditorStore.getState().reconcileServerChanges({
      modelId: "model-1", draftRevision: 1, comparison: "invalid",
    }));
    await userEvent.click(confirm);
    expect(screen.getByTestId("btn-deploy")).toBeDisabled();
    expect(deploy).not.toHaveBeenCalled();
  });

  /** Bug-14343. */
  it.each([null, 2])("publishes the confirmed save over version %s although a newer one arrives", async (deployedVersion) => {
    useModelEditorStore.getState().markClean({ deployedVersion });
    const published = Promise.withResolvers<{ last_deployed_at: string }>();
    const deploy = vi.spyOn(versionsApi, "deploy").mockReturnValue(published.promise as never);

    renderToolbar(false, deployedVersion != null);
    if (deployedVersion) expect(screen.getByTestId("btn-undeploy")).toBeEnabled();
    await userEvent.click(screen.getByTestId("btn-deploy"));
    const confirm = await screen.findByRole("button", { name: "Deploy v3" });
    // Another modeller saves v4 while the confirmation is open.
    savedVersions(3, 4);
    act(() => useModelEditorStore.getState().setModel({
      modelId: "model-1", lastSavedVersion: 4, deployedVersion, lastDeployedAt: null,
    }));
    await userEvent.click(confirm);
    await waitFor(() => expect(deploy).toHaveBeenCalledWith("project-1", "model-1", "version-3"));
    // An edit made while the deployment runs stays unsaved.
    act(() => useModelEditorStore.getState().markDirty());
    await act(async () => published.resolve({ last_deployed_at: "2026-09-29T00:00:00Z" }));

    expect(useModelEditorStore.getState()).toMatchObject({ deployedVersion: 3, lastSavedVersion: 4, isDirty: true });
    expect(screen.getByTestId("btn-deploy")).toBeInTheDocument();
  });

  it("publishes nothing when the saved version it would confirm cannot be deployed", async () => {
    savedVersions({ version_number: 3, snapshot_unavailable: true });
    const deploy = vi.spyOn(versionsApi, "deploy");
    renderToolbar(false, false);
    await userEvent.click(screen.getByTestId("btn-deploy"));

    await waitFor(() => expect(useBuilderStore.getState().globalMessage?.text).toContain("v3"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(deploy).not.toHaveBeenCalled();
  });
});

describe("ModelBuilder toolbar undeploy keeps the draft", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  // Bug-14563: undeploy moves only the deploy pointer; unsaved edits stay
  // marked unsaved, so the navigation guard and Save keep treating them so.
  it("leaves unsaved edits marked unsaved after undeploying", async () => {
    useModelEditorStore.getState().clearModel();
    useModelEditorStore.getState().setModel({
      modelId: "model-1", lastSavedVersion: 2, deployedVersion: 2, lastDeployedAt: null,
    });
    useModelEditorStore.getState().markDirty();
    const undeploy = vi.spyOn(versionsApi, "undeploy").mockResolvedValue({} as never);

    renderToolbar(false, true);
    await userEvent.click(screen.getByTestId("btn-undeploy"));
    const dialog = await screen.findByRole("dialog");
    await userEvent.type(within(dialog).getByRole("textbox"), "undeploy");
    await userEvent.click(within(dialog).getByRole("button", { name: "Undeploy" }));

    await waitFor(() => expect(undeploy).toHaveBeenCalledWith("project-1", "model-1"));
    await waitFor(() => expect(useModelEditorStore.getState().deployedVersion).toBeNull());
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });
});
