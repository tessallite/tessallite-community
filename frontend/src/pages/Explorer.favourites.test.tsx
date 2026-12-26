/**
 * Bug-8183 — model favourites are a user artifact, not a browser artifact.
 *
 * Before this landed, `pinnedModels` was seeded from and written to
 * `localStorage["pinned_models_<tenant>"]`, so a pin died with the browser
 * profile. These tests assert the pin comes from the server with NO localStorage
 * involved, that toggling writes through the preferences API with the "model"
 * entity type, and that tenant-only browser pins stay unclaimed.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { clearSession, dispatchSessionAuthenticated } from "../api/auth";
import { queryClient } from "../api/queryClient";

/** Full-suite load can starve the default 1s waitFor; keep assertions strict. */
const settle = { timeout: 10_000 };

const getFavouriteModelsMock = vi.fn();
const toggleFavouriteMock = vi.fn();
const deployModelMock = vi.fn();
const savedVersionMock = vi.fn();
const confirmMock = vi.fn();
const listProjectsMock = vi.fn();
const undeployModelMock = vi.fn();
const listModelsMock = vi.fn();
const renameModelMock = vi.fn().mockRejectedValue({ response: { data: { detail: "Name already used" } } });
const createModelMock = vi.fn();
const tenantMeMock = vi.fn();

vi.mock("../api/client", () => ({
  projectsApi: {
    list: (...args: unknown[]) => listProjectsMock(...args),
  },
  modelsApi: {
    update: (...args: unknown[]) => renameModelMock(...args),
    delete: vi.fn().mockResolvedValue({ data: {
      manual_cleanup: ["archive.summary"], cleanup_unconfirmed: ["scratch.details"],
    } }),
    list: (...args: unknown[]) => listModelsMock(...args),
    create: (...args: unknown[]) => createModelMock(...args),
  },
  tenantsApi: {
    me: (...args: unknown[]) => tenantMeMock(...args),
  },
  preferencesApi: {
    getFavouriteModels: (...args: unknown[]) => getFavouriteModelsMock(...args),
    toggleFavourite: (...args: unknown[]) => toggleFavouriteMock(...args),
  },
}));

vi.mock("../api/agentApi", () => ({
  agentApi: { getConfig: vi.fn().mockResolvedValue({}) },
}));

vi.mock("../api/versionsApi", async () => {
  const actual = await vi.importActual<typeof import("../api/versionsApi")>(
    "../api/versionsApi",
  );
  return {
    ...actual,
    versionsApi: {
      ...actual.versionsApi,
      deploy: (...args: unknown[]) => deployModelMock(...args),
      savedVersion: (...args: unknown[]) => savedVersionMock(...args),
      undeploy: (...args: unknown[]) => undeployModelMock(...args),
    },
  };
});

vi.mock("../i18n", () => ({
  useT: () => (key: string, vars?: Record<string, string | number>) => {
    const messages: Record<string, string> = {
      "explorer.manualCleanup": "Manual {{tables}}",
      "explorer.pendingCleanup": "Pending {{tables}}",
      "deploy.joinPopulationBlockedTitle": "Deployment blocked by join-population policy",
      "deploy.joinPopulationBlockedSummary": "A measured join effect is above the system threshold ({{threshold}}).",
      "deploy.joinPopulationOffenders": "Join-population offenders",
      "deploy.joinPopulationUnknownJoin": "Join {{id}}",
      "deploy.joinPopulationOffenderDetail": "Measured effect: {{effect}} · reason: {{reason}}",
      "deploy.joinPopulationMeasuredReason": "measured",
      "deploy.joinPopulationBlockedAction": "Declare the join's population role accurately or fix the join/source data, then deploy again.",
      "deploy.openJoins": "Open Joins",
    };
    let text = messages[key] ?? key;
    for (const [name, value] of Object.entries(vars ?? {})) {
      text = text.replaceAll(`{{${name}}}`, String(value));
    }
    return text;
  },
}));

vi.mock("../components/Confirm", () => ({
  useConfirm: () => confirmMock,
}));

vi.mock("../components/HelpIconButton", () => ({ default: () => null }));
vi.mock("../components/importExport/ProjectImportExportDialog", () => ({
  default: () => null,
}));
vi.mock("../components/importExport/ModelImportExportDialog", () => ({
  default: () => null,
}));
vi.mock("../components/Settings/ProjectConfigDrawer", () => ({
  default: () => null,
}));

const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", () => ({
  useNavigate: () => navigate,
}));

import Explorer from "./Explorer";

const PROJECT = { id: "p1", slug: "project1", display_name: "Project One", is_active: true };
const MODELS = [
  { id: "m1", slug: "modelx", display_name: "Model X", deployed_version_id: null },
  { id: "m2", slug: "modely", display_name: "Model Y", deployed_version_id: null },
];

function renderExplorer(qc = new QueryClient({ defaultOptions: { queries: { retry: false } } }), userId = "alice", initialProjectId?: string, tourPanel?: string) {
  return render(
    <QueryClientProvider client={qc}>
      <Explorer userId={userId} initialProjectId={initialProjectId} tourPanel={tourPanel} />
    </QueryClientProvider>,
  );
}

/** The star button carries the pinned state in its aria-label. */
function pinButton(displayName: string) {
  return (
    screen.queryByLabelText(`common.unpin ${displayName}`) ??
    screen.getByLabelText(`common.pin ${displayName}`)
  );
}

/**
 * A stateful fake of the preferences store, so a toggle actually changes what
 * the next read returns. A mock that always answers the same list would let an
 * optimistic-only implementation pass while nothing was ever persisted.
 */
let serverFavourites: string[] = [];

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  localStorage.setItem("user_role", "tenant_admin");
  serverFavourites = [];
  listProjectsMock.mockResolvedValue([PROJECT]);
  listModelsMock.mockResolvedValue(MODELS);
  tenantMeMock.mockResolvedValue({ display_name: "Acme" });
  deployModelMock.mockReset();
  confirmMock.mockReset().mockResolvedValue(true);
  savedVersionMock.mockReset().mockImplementation(async (_p: string, _m: string, n: number) => ({
    id: `version-${n}`, version_number: n,
  }));
  getFavouriteModelsMock.mockImplementation(async () => ({
    model_ids: [...serverFavourites],
  }));
  toggleFavouriteMock.mockImplementation(async (
    _p: string, _m: string, body: { entity_id: string; favourited?: boolean },
  ) => {
    const id = body.entity_id;
    const want = body.favourited ?? !serverFavourites.includes(id);
    if (!want) {
      serverFavourites = serverFavourites.filter((x) => x !== id);
      return { favourited: false };
    }
    serverFavourites = [id, ...serverFavourites.filter((x) => x !== id)];
    return { favourited: true };
  });
});

afterEach(() => {
  cleanup();
});

describe("Explorer access and loading", () => {
  it("scopes project and model controls to the caller's grants", async () => {
    localStorage.setItem("user_role", "member");
    const otherProject = {
      ...PROJECT, id: "p2", display_name: "Project Two", caller_can_author: false,
    };
    listProjectsMock.mockResolvedValue([{ ...PROJECT, caller_can_author: true }, otherProject]);
    listModelsMock.mockImplementation(async (projectId: string) => projectId === PROJECT.id
      ? [
          { ...MODELS[0], caller_can_author: true },
          { ...MODELS[1], caller_can_author: false },
        ]
      : []);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderExplorer(qc);

    await screen.findByText("Model X");
    expect(screen.getByLabelText("common.rename Project One")).toBeInTheDocument();
    expect(screen.queryByLabelText("common.rename Project Two")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "explorer.addModel" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "explorer.modelImportExport" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "explorer.projectSettings" })).toBeInTheDocument();
    for (const action of ["explorer.deploy", "common.rename", "common.delete"]) {
      expect(screen.getByLabelText(`${action} Model X`)).toBeInTheDocument();
      expect(screen.queryByLabelText(`${action} Model Y`)).not.toBeInTheDocument();
    }
    expect(screen.queryByLabelText("common.delete Project One")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("explorer.createProject")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "explorer.selectProject Project Two" }));

    await screen.findByText("explorer.noModels");
    expect(screen.queryByLabelText("explorer.addModel")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("explorer.modelImportExport")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("explorer.projectSettings")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "explorer.selectProject Project One" }));
    await screen.findByLabelText("explorer.addModel");
    listProjectsMock.mockResolvedValue([otherProject]);
    await act(async () => { await qc.invalidateQueries({ queryKey: ["projects"] }); });
    await waitFor(() => expect(screen.queryByLabelText("explorer.addModel")).not.toBeInTheDocument());
    expect(screen.queryByText("Model X")).not.toBeInTheDocument();
  });

  /** Bug-14343. */
  it("offers publication beside withdrawal for a newer save and publishes the confirmed one", async () => {
    const savedModels = (saved: number) => MODELS.map((model, index) => ({
      ...model, caller_can_author: true, deployed_version_id: "live",
      deployed_version_number: 2, last_saved_version_number: saved - index,
    }));
    // The card predates a save made in another session.
    listModelsMock.mockResolvedValue(savedModels(3));
    savedVersionMock.mockResolvedValue({ id: "version-4", version_number: 4 });
    renderExplorer();
    expect(await screen.findByLabelText("explorer.undeploy Model X")).toBeEnabled();
    expect(screen.queryByLabelText("explorer.deploy Model Y")).toBeNull();

    confirmMock.mockResolvedValueOnce(false);
    await userEvent.click(screen.getByLabelText("explorer.deploy Model X"));
    await waitFor(() => expect(confirmMock).toHaveBeenCalledTimes(1));
    expect(deployModelMock).not.toHaveBeenCalled();

    const answer = Promise.withResolvers<boolean>();
    confirmMock.mockReturnValueOnce(answer.promise);
    await userEvent.click(screen.getByLabelText("explorer.deploy Model X"));
    await waitFor(() => expect(confirmMock).toHaveBeenCalledTimes(2));
    // Another modeller saves v5 while the confirmation for v4 is open.
    listModelsMock.mockResolvedValue(savedModels(5));
    answer.resolve(true);
    await waitFor(() => expect(deployModelMock).toHaveBeenCalledWith("p1", "m1", "version-4"));
    expect(savedVersionMock).toHaveBeenLastCalledWith("p1", "m1", 3);
  });

  it("publishes nothing when the saved version shown can no longer be deployed", async () => {
    listModelsMock.mockResolvedValue([{
      ...MODELS[0], caller_can_author: true, deployed_version_id: "live",
      deployed_version_number: 2, last_saved_version_number: 3,
    }]);
    savedVersionMock.mockResolvedValue(null);
    renderExplorer();
    await userEvent.click(await screen.findByLabelText("explorer.deploy Model X"));
    await waitFor(() => expect(confirmMock).toHaveBeenCalledWith(expect.objectContaining({
      mode: "simple", message: "versions.deployVersionUnavailable",
    })));
    expect(deployModelMock).not.toHaveBeenCalled();
  });

  it("retries a failed project load and distinguishes a member's empty workspace", async () => {
    localStorage.setItem("user_role", "member");
    listProjectsMock.mockResolvedValue([]).mockRejectedValueOnce(new Error("Unavailable"));

    renderExplorer();

    expect(await screen.findByRole("alert")).toHaveTextContent("explorer.projectsLoadFailed");
    expect(screen.queryByText("explorer.selectOrCreateProject")).not.toBeInTheDocument();
    expect(screen.queryByText("explorer.noProjects")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "common.retry" }));

    expect(await screen.findByText("explorer.noProjects")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("explorer.createProject")).not.toBeInTheDocument();
  });

  it("retries a failed model load in the selected project", async () => {
    listModelsMock.mockRejectedValueOnce(new Error("Unavailable"));

    renderExplorer();

    expect(await screen.findByRole("alert")).toHaveTextContent("explorer.modelsLoadFailed");
    expect(screen.queryByText("explorer.noModels")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "common.retry" }));

    expect(await screen.findByText("Model X")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("Bug-8183 — model favourites come from the server", () => {
  it("pins a model the server reports as favourite with nothing in localStorage", async () => {
    serverFavourites = ["m2"];

    renderExplorer();

    await waitFor(() => expect(screen.getByText("Model Y")).toBeInTheDocument(), settle);
    await waitFor(
      () => expect(screen.getByLabelText("common.unpin Model Y")).toBeInTheDocument(),
      settle,
    );
    // The other model in the same project is untouched, so the pin is per
    // model rather than a blanket "something is favourited" flag.
    expect(screen.getByLabelText("common.pin Model X")).toBeInTheDocument();
    expect(localStorage.getItem("pinned_models_")).toBeNull();
    expect(getFavouriteModelsMock).toHaveBeenCalledWith("p1");
  });

  it("writes a toggle through the preferences API as an entity_type of model", async () => {
    renderExplorer();
    await waitFor(() => expect(screen.getByText("Model X")).toBeInTheDocument(), settle);

    await userEvent.click(pinButton("Model X"));

    await waitFor(
      () =>
        expect(toggleFavouriteMock).toHaveBeenCalledWith("p1", "m1", {
          entity_type: "model",
          entity_id: "m1",
          // Bug-7450: the desired state is sent, so the write is idempotent.
          favourited: true,
        }),
      settle,
    );
    // Still pinned after the refetch, so the state survived the round trip
    // rather than existing only in the optimistic cache write.
    await waitFor(
      () => expect(screen.getByLabelText("common.unpin Model X")).toBeInTheDocument(),
      settle,
    );
    expect(serverFavourites).toEqual(["m1"]);
  });

  it("restores the star when the server refuses the toggle", async () => {
    serverFavourites = ["m1"];
    toggleFavouriteMock.mockRejectedValue(new Error("boom"));

    renderExplorer();
    await waitFor(
      () => expect(screen.getByLabelText("common.unpin Model X")).toBeInTheDocument(),
      settle,
    );

    await userEvent.click(screen.getByLabelText("common.unpin Model X"));

    await waitFor(() => expect(toggleFavouriteMock).toHaveBeenCalled(), settle);
    // Bug-7450: unpinning sends the desired state, not a blind toggle.
    expect(toggleFavouriteMock).toHaveBeenCalledWith("p1", "m1", {
      entity_type: "model",
      entity_id: "m1",
      favourited: false,
    });
    await waitFor(
      () => expect(screen.getByLabelText("common.unpin Model X")).toBeInTheDocument(),
      settle,
    );
  });

  it.each(["success", "failure"])("keeps the next user's favourites after a delayed %s", async (outcome) => {
    serverFavourites = ["m1"];
    let finish!: (value: unknown) => void;
    let fail!: (error: Error) => void;
    toggleFavouriteMock.mockImplementationOnce(() => new Promise((resolve, reject) => {
      finish = resolve;
      fail = reject;
    }));
    const first = renderExplorer(queryClient);
    await userEvent.click(await screen.findByLabelText("common.unpin Model X"));
    await waitFor(() => expect(toggleFavouriteMock).toHaveBeenCalled());
    const pending = queryClient.getMutationCache().getAll().at(-1)!;
    expect(queryClient.getQueryData(["favourite-models", "p1"])).toEqual({ model_ids: [] });

    act(() => clearSession());
    first.unmount();
    serverFavourites = ["m2"];
    dispatchSessionAuthenticated();
    renderExplorer(queryClient);
    await screen.findByLabelText("common.unpin Model Y");
    const reads = getFavouriteModelsMock.mock.calls.length;
    const snapshots: unknown[] = [];
    const unsubscribe = queryClient.getQueryCache().subscribe((event) => {
      if (event.query.queryKey[0] === "favourite-models") snapshots.push(event.query.state.data);
    });
    try {
      await act(async () => {
        if (outcome === "success") finish({ favourited: false });
        else fail(new Error("The previous user's request failed"));
      });
      await waitFor(() => expect(pending.state.status).toBe(outcome === "success" ? "success" : "error"));
      expect(snapshots).not.toContainEqual({ model_ids: ["m1"] });
      expect(queryClient.getQueryData(["favourite-models", "p1"])).toEqual({ model_ids: ["m2"] });
      expect(getFavouriteModelsMock).toHaveBeenCalledTimes(reads);
      expect(screen.getByLabelText("common.pin Model X")).toBeInTheDocument();
    } finally {
      unsubscribe();
      cleanup();
      queryClient.clear();
    }
  });

  it("does not apply an optimistic favourite after its session ends during query cancellation", async () => {
    let resume!: () => void;
    const cancelled = new Promise<void>((resolve) => { resume = resolve; });
    const cancelQueries = queryClient.cancelQueries.bind(queryClient);
    const cancellation = vi.spyOn(queryClient, "cancelQueries").mockImplementation(async (...args) => {
      await cancelQueries(...args);
      await cancelled;
    });
    const first = renderExplorer(queryClient);
    try {
      await userEvent.click(await screen.findByLabelText("common.pin Model X"));
      await waitFor(() => expect(cancellation).toHaveBeenCalled());
      const pending = queryClient.getMutationCache().getAll().at(-1)!;
      act(() => clearSession());
      first.unmount();
      serverFavourites = ["m2"];
      dispatchSessionAuthenticated();
      renderExplorer(queryClient);
      await screen.findByLabelText("common.unpin Model Y");
      await act(async () => resume());
      await waitFor(() => expect(pending.state.status).toBe("error"));
      expect(queryClient.getQueryData(["favourite-models", "p1"])).toEqual({ model_ids: ["m2"] });
      expect(toggleFavouriteMock).not.toHaveBeenCalled();
    } finally {
      resume();
      cancellation.mockRestore();
      cleanup();
      queryClient.clear();
    }
  });

  it("leaves unowned browser pins alone across accounts and persists explicit choices", async () => {
    const legacy = JSON.stringify(["m2"]);
    localStorage.setItem("pinned_models_", legacy);
    for (const [user, name, id] of [["bob", "Model X", "m1"], ["alice", "Model Y", "m2"]]) {
      serverFavourites = [];
      const view = renderExplorer(undefined, user);
      await screen.findByText("Model Y");
      await waitFor(() => expect(getFavouriteModelsMock).toHaveBeenCalled(), settle);
      expect(serverFavourites).toEqual([]);
      await userEvent.click(pinButton(name));
      await waitFor(() => expect(serverFavourites).toEqual([id]), settle);
      view.unmount();
      const again = renderExplorer(undefined, user);
      await screen.findByLabelText(`common.unpin ${name}`);
      expect(localStorage.getItem("pinned_models_")).toBe(legacy);
      expect(toggleFavouriteMock).toHaveBeenCalledTimes(1);
      again.unmount();
      vi.clearAllMocks();
    }
  });

  it("shows rename refusals in the dialog and distinguishes retained tables from pending drops", async () => {
    renderExplorer();
    await userEvent.click(await screen.findByLabelText("common.rename Model X"));
    await userEvent.click(screen.getByRole("button", { name: "common.save" }));
    expect(await screen.findByText("Name already used")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "common.cancel" }));
    await userEvent.click(await screen.findByLabelText("common.delete Model X"));
    expect(await screen.findByText("Manual archive.summary")).toBeVisible();
    expect(screen.getByText("Pending scratch.details")).toBeVisible();
  });

  it("returns to the requested project and isolates project pins by account", async () => {
    listProjectsMock.mockResolvedValue([{ ...PROJECT, id: "other", display_name: "Other" }, PROJECT]);
    const view = renderExplorer(undefined, "alice", PROJECT.id);
    await userEvent.click(await screen.findByLabelText("common.pin Project One"));
    expect(listModelsMock.mock.calls[0][0]).toBe(PROJECT.id);
    view.unmount();
    const other = renderExplorer(undefined, "bob");
    expect(await screen.findByLabelText("common.pin Project One")).toBeEnabled();
    other.unmount();
    renderExplorer();
    expect(await screen.findByLabelText("common.unpin Project One")).toBeEnabled();
  });

  it("filters by slug and keeps a cancelled deployment offline", async () => {
    renderExplorer();
    const search = await screen.findByRole("searchbox");
    await userEvent.type(search, "MODELX");
    expect(screen.queryByLabelText("explorer.deploy Model Y")).toBeNull();
    confirmMock.mockResolvedValueOnce(false);
    await userEvent.click(screen.getByLabelText("explorer.deploy Model X"));
    expect(deployModelMock).not.toHaveBeenCalled();
    expect(screen.getByText("explorer.startConversation").closest("button")).toBeDisabled();
    await userEvent.clear(search);
    expect(screen.getByLabelText("explorer.deploy Model Y")).toBeEnabled();
  });

  it.each(["undeploy", "create", "rename"])("refreshes the originating project after a delayed %s", async (action) => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    listProjectsMock.mockResolvedValue([PROJECT, { ...PROJECT, id: "p2", display_name: "Project Two" }]);
    const initial = { ...MODELS[0], deployed_version_id: "v1" };
    const result = action === "create" ? { ...MODELS[1], slug: "updated", display_name: "Updated" }
      : action === "rename" ? { ...initial, display_name: "Updated" } : MODELS[0];
    let models: (typeof initial | typeof result)[] = [initial];
    listModelsMock.mockImplementation(async (projectId: string) => projectId === PROJECT.id ? models : []);
    let finish!: () => void;
    const pending = new Promise((resolve) => {
      finish = () => {
        models = action === "create" ? [initial, result] : [result];
        resolve(result);
      };
    });
    renderExplorer(qc);
    await screen.findByText("Model X");
    if (action === "undeploy") {
      undeployModelMock.mockReturnValueOnce(pending);
      await userEvent.click(screen.getByLabelText("explorer.undeploy Model X"));
      await waitFor(() => expect(undeployModelMock).toHaveBeenCalledWith("p1", "m1"), settle);
    } else {
      if (action === "create") {
        createModelMock.mockReturnValueOnce(pending);
        await userEvent.click(screen.getByLabelText("explorer.addModel"));
        await userEvent.type(screen.getByLabelText("common.slug"), "updated");
        await userEvent.click(screen.getByRole("button", { name: "common.create" }));
      } else {
        renameModelMock.mockReturnValueOnce(pending);
        await userEvent.click(screen.getByLabelText("common.rename Model X"));
        await userEvent.clear(screen.getByLabelText("common.displayName"));
        await userEvent.type(screen.getByLabelText("common.displayName"), "Updated");
        await userEvent.click(screen.getByRole("button", { name: "common.save" }));
      }
      await userEvent.click(screen.getByRole("button", { name: "common.cancel" }));
    }
    await userEvent.click(await screen.findByRole("button", { name: "explorer.selectProject Project Two" }));
    await screen.findByText("explorer.noModels");
    await act(async () => { finish(); });
    await waitFor(() => expect(qc.getQueryState(["models", "p1"])?.isInvalidated).toBe(true), settle);
    await userEvent.click(screen.getByRole("button", { name: "explorer.selectProject Project One" }));
    if (action === "undeploy") expect(await screen.findByLabelText("explorer.deploy Model X")).toBeEnabled();
    else expect(await screen.findByText("Updated")).toBeVisible();
  });

  it.each([false, true])("keeps both refusal details with the publishing project (switch early %s)", async (early) => {
    listProjectsMock.mockResolvedValue([PROJECT, { ...PROJECT, id: "p2", display_name: "Project Two" }]);
    let refuse!: (reason: unknown) => void;
    deployModelMock.mockImplementation(() => new Promise((_, reject) => { refuse = reject; }));
    const error = {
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
    };
    renderExplorer();
    await waitFor(() => expect(screen.getByText("Model X")).toBeInTheDocument(), settle);

    await userEvent.click(screen.getByLabelText("explorer.deploy Model X"));
    await waitFor(() => expect(deployModelMock).toHaveBeenCalledWith("p1", "m1", undefined), settle);
    if (early) await userEvent.click(screen.getByRole("button", { name: "explorer.selectProject Project Two" }));
    await act(async () => { refuse(error); });
    if (early) {
      expect(screen.queryByTestId("join-population-blocked-notice")).not.toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "explorer.selectProject Project One" }));
    }
    await waitFor(
      () => expect(screen.getByTestId("join-population-blocked-notice")).toBeInTheDocument(),
      settle,
    );
    expect(screen.getByText("Fact.customer_id ↔ Customer.id")).toBeInTheDocument();
    expect(screen.getByText("Fact.region_id ↔ Region.id")).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "explorer.selectProject Project Two" }));
    expect(screen.queryByTestId("join-population-blocked-notice")).not.toBeInTheDocument();
  });

  it("Bug-10502: shows the fact-group refusal message and its blocking items instead of crashing", async () => {
    deployModelMock.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            code: "FACT_GROUP_ASSISTANT_BLOCKED",
            message: "Deployment refused: a fact group has facts that are not linked.",
            items: [
              { key: "k1", kind: "group_not_connected", group_id: "g1", table_ids: ["t1", "t2"], situation: null },
              { key: "k2", kind: "several_paths", group_id: "g1", table_ids: ["t3"], situation: "fact_loop" },
            ],
          },
        },
      },
    });
    renderExplorer();
    await waitFor(() => expect(screen.getByText("Model X")).toBeInTheDocument(), settle);

    await userEvent.click(screen.getByLabelText("explorer.deploy Model X"));
    await waitFor(
      () => expect(screen.getByTestId("join-population-blocked-notice")).toBeInTheDocument(),
      settle,
    );
    expect(
      screen.getByText("Deployment refused: a fact group has facts that are not linked."),
    ).toBeInTheDocument();
    expect(screen.getByText("factGroupAssistant.kind.group_not_connected")).toBeInTheDocument();
    expect(screen.getByText("factGroupAssistant.kind.several_paths")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "deploy.openFactGroups" })).toBeInTheDocument();
  });
});


describe("Bug-10020 — model creation explains the failure", () => {
  it.each([
    [{ response: { data: { detail: "License not activated. Open License & Edition." } } }, "License not activated. Open License & Edition."],
    [{ response: { data: { detail: "Model limit reached: 5 of 5." } } }, "Model limit reached: 5 of 5."],
    [{ response: { data: { detail: "Model with this slug already exists" } } }, "Model with this slug already exists"],
    [{}, "explorer.failedToCreateModel"],
  ])("shows backend detail or a fallback", async (error, expected) => {
    createModelMock.mockRejectedValueOnce(error);
    renderExplorer();
    await screen.findByText("Model X");
    await userEvent.click(screen.getByLabelText("explorer.addModel"));
    await userEvent.type(screen.getByLabelText("common.slug"), "testmodel11");
    await userEvent.click(screen.getByRole("button", { name: "common.create" }));
    expect(await screen.findByText(expected)).toBeInTheDocument();
    expect(createModelMock).toHaveBeenCalledWith("p1", { slug: "testmodel11", display_name: undefined });
  });
});

it("opens the tour tool on the chosen model", async () => {
  localStorage.setItem("tenant_id", "acme");
  renderExplorer(undefined, undefined, undefined, "measure-query");
  await userEvent.click(await screen.findByRole("button", { name: "explorer.openModel Model X" }));
  expect(navigate).toHaveBeenCalledWith("/tenants/acme/projects/p1/models/m1?panel=measure-query");
});
