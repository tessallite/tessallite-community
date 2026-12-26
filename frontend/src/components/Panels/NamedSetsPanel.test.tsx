import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { NamedSetUpdate } from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import { isApplyingHistory, useModelEditorStore } from "../../store/useModelEditorStore";
import { useCanvasHistory } from "../Builder/useCanvasHistory";
import { ConfirmProvider } from "../Confirm";

const listSetsMock = vi.fn();
const createSetMock = vi.fn();
const updateSetMock = vi.fn();
const deleteSetMock = vi.fn();
const validateMock = vi.fn();
const previewMock = vi.fn();
const listDimsMock = vi.fn();
const versionsMock = vi.fn();
const revertMock = vi.fn();
const certifyMock = vi.fn();
const deprecateMock = vi.fn();
const modelAccess = { canAdmin: true, deployedVersion: "v1" };
// Named Queries (strategy §12) — the panel now hosts the third kind.
const listNqMock = vi.fn();
const deleteNqMock = vi.fn();

vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {get: vi.fn().mockImplementation(async () => ({
    id: "m-1", deployed_version_id: modelAccess.deployedVersion, caller_can_admin: modelAccess.canAdmin,
  }))},
  personasApi: {list: vi.fn().mockResolvedValue([{id: "analyst"}])},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales"}, {id: "cost"}])},
  fieldCompatibilityApi: {get: vi.fn().mockImplementation(async (_p, modelId, scope) => ({field_surface: {
    model_id: modelId, deployed_version_id: "v1", persona_id: scope?.personaId, fact_group_id: scope?.factGroupId,
    dimensions: ["d1", "d2"], measures: [], hierarchies: [], columns: ["col-1", "col-2"],
  }}))},
  queryRouterApiClient: {discoverMembers: vi.fn().mockResolvedValue({members: []})},
  namedSetsApi: {
    _cachedMemberCap: 1000,
    list: (...args: unknown[]) => listSetsMock(...args),
    create: (...args: unknown[]) => createSetMock(...args),
    update: (...args: unknown[]) => updateSetMock(...args),
    deleteForUndo: (...args: unknown[]) => deleteSetMock(...args),
    validate: (...args: unknown[]) => validateMock(...args),
    preview: (...args: unknown[]) => previewMock(...args),
    versions: (...args: unknown[]) => versionsMock(...args),
    revert: (...args: unknown[]) => revertMock(...args),
    certify: (...args: unknown[]) => certifyMock(...args),
    deprecate: (...args: unknown[]) => deprecateMock(...args),
    listUsage: vi.fn().mockResolvedValue([]),
    reportUsage: vi.fn().mockResolvedValue({}),
    refresh: vi.fn().mockResolvedValue({ id: "ns1", builder_definition: { members: [], last_refreshed_at: null } }),
  },
  namedQueriesApi: {
    list: (...args: unknown[]) => listNqMock(...args),
    get: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: (...args: unknown[]) => deleteNqMock(...args),
    validate: vi.fn(),
    refresh: vi.fn(),
    listRuns: vi.fn().mockResolvedValue([]),
  },
  projectSettingsApi: {
    list: vi.fn().mockResolvedValue([]),
  },
  measuresApi: { list: vi.fn().mockResolvedValue([{ id: "sales", name: "Revenue" }]) },
  dimensionsApi: {
    list: (...args: unknown[]) => listDimsMock(...args),
  },
  preferencesApi: {
    get: vi.fn().mockResolvedValue({ favourites: { kpi: [], named_set: [] }, recently_used: { kpi: [], named_set: [] } }),
    toggleFavourite: vi.fn().mockResolvedValue({ favourited: true }),
    recordRecentlyUsed: vi.fn().mockResolvedValue({ recorded: true }),
  },
}));

vi.mock("../../auth/currentUser", () => ({
  canEditModelConfig: () => true,
  isTenantAdmin: () => true,
}));

const mockNeedsSaveOrDeploy = vi.fn().mockReturnValue(false);
vi.mock("../../store/useModelEditorStore", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../store/useModelEditorStore")>(),
  useModelNeedsSaveOrDeploy: () => mockNeedsSaveOrDeploy(),
}));

import NamedSetsPanel from "./NamedSetsPanel";
import { queryRouterApiClient } from "../../api/client";

const SAMPLE_DIMS = [
  { id: "d1", name: "Customer", display_name: "Customer", source_column_id: "col-1" },
  { id: "d2", name: "Product", display_name: "Product", source_column_id: "col-2" },
];

const SAMPLE_SETS = [
  {
    id: "ns1",
    name: "top_customers",
    display_name: "Top Customers",
    description: "Top 10 by revenue",
    display_folder: "Customer Lists",
    scope: 2,
    expression: "{TopCount([Customer].Members, 10, [Measures].[Revenue])}",
    dimensions: "[Customer]",
    list_type: "dynamic_top_n",
    certification_status: "certified",
    owner_user_id: null,
    builder_definition: {
      type: "topN",
      entity: "Customer",
      count: 10,
      measure: "Revenue",
      direction: "top",
    },
    created_at: "2026-01-01",
    updated_at: "2026-01-01",
  },
  {
    id: "ns2",
    name: "vip_payment",
    display_name: "VIP Payments",
    description: null,
    display_folder: null,
    scope: 1,
    expression: "{ [Payment].[Type].&[Credit], [Payment].[Type].&[Wire] }",
    dimensions: "[Payment]",
    list_type: "fixed",
    certification_status: "draft",
    owner_user_id: null,
    builder_definition: null,
    created_at: "2026-01-01",
    updated_at: "2026-01-01",
  },
];

const SAMPLE_SQL_FIXED_SET = {
  id: "ns3",
  name: "active_channels",
  display_name: "Active Channels",
  description: "Channels for SQL filtering",
  display_folder: null,
  scope: 2,
  expression: "",
  dimensions: null,
  list_type: "sql_fixed",
  certification_status: "draft",
  owner_user_id: null,
  builder_definition: {
    type: "fixedMembers",
    dimension: "Customer",
    column_id: "col-1",
    data_type: "string" as const,
    members: ["online", "retail", "wholesale"],
  },
  created_at: "2026-01-01",
  updated_at: "2026-01-01",
};

function CanvasHistoryControls({ qc }: { qc: QueryClient }) {
  const { undo, redo, canUndo, canRedo } = useCanvasHistory([], () => {}, "proj-1", "model-1", qc);
  return <>
    <button disabled={!canUndo} onClick={undo}>Undo</button>
    <button disabled={!canRedo} onClick={redo}>Redo</button>
  </>;
}

function renderPanel(withHistory = false, qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })) {
  return render(
    <QueryClientProvider client={qc}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
          <Routes>
            <Route
              path="/p/:projectId/m/:modelId"
              element={<>
                {withHistory && <CanvasHistoryControls qc={qc} />}
                <NamedSetsPanel />
              </>}
            />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

describe("NamedSetsPanel", () => {
  beforeEach(() => {
    useModelEditorStore.getState().clearModel();
    modelAccess.canAdmin = true;
    modelAccess.deployedVersion = "v1";
    listSetsMock.mockReset();
    createSetMock.mockReset();
    updateSetMock.mockReset();
    deleteSetMock.mockReset();
    validateMock.mockReset();
    previewMock.mockReset();
    listDimsMock.mockReset();
    versionsMock.mockReset();
    revertMock.mockReset();
    certifyMock.mockReset();
    deprecateMock.mockReset();
    listNqMock.mockReset();
    listNqMock.mockResolvedValue([]);
    deleteNqMock.mockReset();
    deleteNqMock.mockResolvedValue(undefined);
    mockNeedsSaveOrDeploy.mockReturnValue(false);
  });

  it("renders heading", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue([]);
    renderPanel();
    expect(screen.getByText("Named Queries")).toBeTruthy();
  });

  it("shows empty state when no sets exist", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue([]);
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText(/No named sets defined/)).toBeTruthy();
    });
  });

  it("shows set cards with list_type and certification chips", async () => {
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
      expect(screen.getByText("VIP Payments")).toBeTruthy();
    });
    expect(screen.getByText("Dynamic")).toBeTruthy();
    expect(screen.getByText("Fixed")).toBeTruthy();
    expect(screen.getByText("certified")).toBeTruthy();
  });

  it("opens tabbed create dialog with all 4 tabs", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByText("Add Named Set")).toBeTruthy();
    });
    expect(screen.getByRole("tab", { name: "Basics" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "List Rule" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Governance" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Preview" })).toBeTruthy();
  });

  it("Preview tab is enabled for new sets (preview-by-definition)", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Preview" })).toBeTruthy();
    });
    const previewTab = screen.getByRole("tab", { name: "Preview" });
    expect(
      previewTab.classList.contains("Mui-disabled") ||
        previewTab.getAttribute("aria-disabled") === "true" ||
        (previewTab as HTMLButtonElement).disabled,
    ).toBe(false);
  });

  it.each([
    ["a refused preview", () => previewMock.mockRejectedValue({ response: { data: { detail: "Not allowed here" } } }), "Not allowed here"],
    ["an interrupted preview", () => previewMock.mockRejectedValue(new Error("")), "Could not load the member preview."],
    ["a denied preview", () => previewMock.mockResolvedValue({
      items: [], total_count: 0, truncated: false, explanation: null, warnings: ["Row security hides every row"],
    }), /Row security hides every row/],
    ["an empty list", () => previewMock.mockResolvedValue({
      items: [], total_count: 0, truncated: false, explanation: null, warnings: [],
    }), "No preview data."],
  ] as const)("tells %s apart from an empty list", async (_case, arrange, message) => {
    arrange();
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();
    const user = userEvent.setup();
    await screen.findByText("Top Customers");
    await user.click(screen.getAllByText("Edit")[0]);
    await user.click(await screen.findByRole("tab", { name: "Preview" }));
    expect(await screen.findByText(message)).toBeVisible();
    expect(Boolean(screen.queryByText("No preview data."))).toBe(message === "No preview data.");
  });

  it("switches to List Rule tab and shows list type selector", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "List Rule" })).toBeTruthy();
    });
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByText("Validate")).toBeTruthy();
    });
  });

  it("shows the incomplete-list notice only for a truncated dimension", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    vi.mocked(queryRouterApiClient.discoverMembers)
      .mockResolvedValueOnce({members: [{name: "Alpha", key: "A"}], levels: [], truncated: true})
      .mockResolvedValueOnce({members: [{name: "Beta", key: "B"}], levels: [], truncated: false});
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));
    await user.click(screen.getByRole("tab", {name: "List Rule"}));
    const dialog = within(screen.getByRole("dialog"));
    await user.click(dialog.getByRole("combobox", {name: "List type"}));
    await user.click(screen.getByRole("option", {name: "Fixed"}));
    await user.click(dialog.getByRole("combobox", {name: "Dimension"}));
    await user.click(await screen.findByRole("option", {name: "Customer"}));
    const notice = "Only part of the member list is shown.";
    expect(await dialog.findByText(notice)).toBeTruthy();

    await user.click(dialog.getByRole("combobox", {name: "Dimension"}));
    await user.click(screen.getByRole("option", {name: "Product"}));
    expect(await dialog.findByText("Select members to include in the set.")).toBeTruthy();
    expect(dialog.queryByText(notice)).toBeNull();
  });

  it("validation button calls validate endpoint and shows result", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    validateMock.mockResolvedValue({
      is_valid: true,
      errors: [],
      warnings: [],
      explanation: "Returns top 10 customers",
      estimated_cost_band: "low",
    });
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "List Rule" })).toBeTruthy();
    });
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByText("Validate")).toBeTruthy();
    });
    await user.click(screen.getByText("Validate"));

    await waitFor(() => {
      expect(validateMock).toHaveBeenCalledWith("proj-1", "model-1",
        expect.objectContaining({list_type: "fixed"}), undefined);
      expect(screen.getByText("Expression is valid.")).toBeTruthy();
      expect(screen.getByText("Returns top 10 customers")).toBeTruthy();
    });
  });

  it("validation shows errors for invalid expression", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    validateMock.mockResolvedValue({
      is_valid: false,
      errors: ["Blocked function: DRILLDOWNLEVEL"],
      warnings: [],
      explanation: null,
      estimated_cost_band: null,
    });
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "List Rule" })).toBeTruthy();
    });
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByText("Validate")).toBeTruthy();
    });
    await user.click(screen.getByText("Validate"));

    await waitFor(() => {
      expect(
        screen.getByText("Blocked function: DRILLDOWNLEVEL"),
      ).toBeTruthy();
    });
  });

  it("opens edit dialog with pre-filled data", async () => {
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    const editButtons = screen.getAllByText("Edit");
    await user.click(editButtons[0]);

    await waitFor(() => {
      expect(screen.getByText("Edit Named Set")).toBeTruthy();
    });
    const nameField = screen.getByLabelText("Name");
    expect((nameField as HTMLInputElement).value).toBe("top_customers");
    expect((nameField as HTMLInputElement).disabled).toBe(true);
  });

  it("shows the governance tab with no scope choice (Bug-7258)", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Governance" })).toBeTruthy();
    });
    await user.click(screen.getByRole("tab", { name: "Governance" }));

    // Owner decision 2026-09-30: every named set is modeller-defined on the
    // server and published as Global, so there is no scope choice to make.
    await waitFor(() => {
      expect(screen.getByLabelText(/Certification/i)).toBeTruthy();
    });
    expect(screen.queryByLabelText(/^Scope$/)).toBeNull();
    expect(screen.queryByText(/Session|Global/)).toBeNull();
  });

  it("shows History tab with version history in edit dialog", async () => {
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    versionsMock.mockResolvedValue([
      {
        id: "v1",
        version_number: 1,
        changed_by: "modeler@test.com",
        changed_at: "2026-05-19T12:00:00Z",
        change_summary: "Updated: expression",
        snapshot: {},
      },
    ]);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByText("Top Customers")).toBeTruthy());

    const editButtons = screen.getAllByText("Edit");
    await user.click(editButtons[0]);
    await waitFor(() => expect(screen.getByRole("tab", { name: /History/ })).toBeTruthy());

    await user.click(screen.getByRole("tab", { name: /History/ }));
    await waitFor(() => {
      expect(screen.getByText("modeler@test.com")).toBeTruthy();
      expect(screen.getByText("Updated: expression")).toBeTruthy();
    });
  });

  it("shows Certify and Deprecate buttons for admin on History tab", async () => {
    const draftSets = [{ ...SAMPLE_SETS[1] }];
    listSetsMock.mockResolvedValue(draftSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    versionsMock.mockResolvedValue([]);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByText("VIP Payments")).toBeTruthy());

    const editButtons = screen.getAllByText("Edit");
    await user.click(editButtons[0]);
    await waitFor(() => expect(screen.getByRole("tab", { name: /History/ })).toBeTruthy());
    await user.click(screen.getByRole("tab", { name: /History/ }));

    await waitFor(() => {
      expect(screen.getByText("Certify")).toBeTruthy();
      expect(screen.getByText("Deprecate")).toBeTruthy();
    });
  });

  it.each(["administrator", "modeller"] as const)(
    "keeps certification separate from definition saves by a model %s",
    async (role) => {
      modelAccess.canAdmin = role === "administrator";
      const draft = { ...SAMPLE_SETS[1], list_type: "advanced_mdx" };
      listSetsMock.mockResolvedValue([role === "administrator" ? draft : {
        ...draft, certification_status: "certified",
      }]);
      listDimsMock.mockResolvedValue(SAMPLE_DIMS);
      updateSetMock.mockResolvedValue(draft);
      renderPanel();

      const user = userEvent.setup();
      await user.click(await screen.findByText("Edit"));
      const description = screen.getByRole("textbox", { name: /Description/ });
      await user.type(description, "Draft definition edit");
      await user.click(screen.getByRole("tab", { name: "Governance" }));
      if (role === "administrator") {
        await user.click(await screen.findByRole("button", { name: "Withdraw certification" }));
        expect(updateSetMock).not.toHaveBeenCalled();
        const confirmDialog = await screen.findByRole("dialog", { name: "Withdraw certification" });
        await user.click(within(confirmDialog).getByRole("button", { name: "Withdraw certification" }));
        await screen.findByText("Certification is now Draft.");
        expect(updateSetMock).toHaveBeenNthCalledWith(1, "proj-1", "model-1", "ns2", {
          certification_status: "draft",
        });
      } else {
        expect(screen.queryByRole("button", { name: "Withdraw certification" })).toBeNull();
      }

      const history: CustomEvent[] = [];
      const onHistory = (event: Event) => history.push(event as CustomEvent);
      window.addEventListener("canvas-history-action", onHistory);
      try {
        await user.click(await screen.findByRole("button", { name: "Update" }));
        await waitFor(() => {
          const saved = updateSetMock.mock.lastCall?.[3];
          expect(saved?.description).toBe("Draft definition edit");
          expect(saved).not.toHaveProperty("certification_status");
          expect(history[0]?.detail.action.undo.data).toEqual(expect.objectContaining({
            description: null,
          }));
          expect(history[0].detail.action.undo.data).not.toHaveProperty("certification_status");
        });
      } finally {
        window.removeEventListener("canvas-history-action", onHistory);
      }
    },
  );

  it.each([
    { label: "Shared", status: "shared", initialDraft: "draft", withdraw: true, editsDefinition: false },
    { label: "Certified", status: "certified", initialDraft: "draft", withdraw: false, editsDefinition: false },
    { label: "Certified", status: "certified", initialDraft: "shared", withdraw: false, editsDefinition: true },
  ])("replays promotion to $label from $initialDraft (after withdrawal: $withdraw)", async ({
    label, status, initialDraft, withdraw, editsDefinition,
  }) => {
    let saved = {
      ...SAMPLE_SETS[1], list_type: "advanced_mdx",
      certification_status: withdraw ? "certified" : initialDraft,
    };
    let published = editsDefinition ? "shared" : "certified";
    let historyVersion = 0;
    const originalPublication = withdraw ? "draft" : published;
    const certificationState = () => ({
      draft_status: saved.certification_status,
      published: { version_id: "version-1", status: published },
      history_version: historyVersion,
    });
    listSetsMock.mockImplementation(async () => [saved]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    useModelEditorStore.getState().setModel({
      modelId: "model-1", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null,
    });
    updateSetMock.mockImplementation(async (_project, _model, _id, patch: NamedSetUpdate) => {
      const before = certificationState();
      const previousDescription = saved.description;
      const { certification_status, certification_replay, ...definition } = patch;
      const { published: targetPublication, history_version: targetVersion,
        expected_history_version: expectedVersion } = certification_replay ?? {};
      if (certification_replay && (expectedVersion !== historyVersion || (targetPublication && targetVersion == null))) {
        throw new Error("Certification history changed since the edit");
      }
      if (certification_replay && !targetPublication &&
          certification_replay.expected_definition_revision !== (previousDescription ?? "original")) {
        throw new Error("Named set definition changed since the certification edit");
      }
      const changedDefinition = definition.description !== undefined && definition.description !== saved.description;
      saved = { ...saved, ...definition } as typeof saved;
      if (!isApplyingHistory()) useModelEditorStore.getState().markDirty();
      if (certification_replay) {
        saved.certification_status = certification_replay.draft_status;
        if (targetPublication && targetVersion != null) {
          historyVersion = targetVersion;
          published = targetPublication.status;
        }
      } else if (certification_status) {
        saved.certification_status = published = certification_status;
        historyVersion += 1;
        if (certification_status === "draft") return saved;
        return {
          ...saved,
          certification_change: {
            before: { ...before, expected_history_version: historyVersion },
            after: { ...certificationState(), expected_history_version: before.history_version },
          },
          definition_certification_change: changedDefinition ? {
            before: {
              draft_status: before.draft_status,
              expected_history_version: before.history_version,
              expected_definition_revision: saved.description,
            },
            after: {
              draft_status: before.draft_status,
              expected_history_version: before.history_version,
              expected_definition_revision: previousDescription ?? "original",
            },
          } : null,
        };
      } else if (changedDefinition && ["certified", "shared"].includes(saved.certification_status)) {
        saved.certification_status = "draft";
      }
      return saved;
    });
    renderPanel(true);

    const user = userEvent.setup();
    await user.click(await screen.findByText("Edit"));
    if (editsDefinition) await user.type(screen.getByRole("textbox", { name: /Description/ }), "Edited definition");
    await user.click(screen.getByRole("tab", { name: "Governance" }));
    let finishListRead: ((rows: (typeof saved)[]) => void) | undefined;
    if (withdraw) {
      const refetch = new Promise<(typeof saved)[]>((resolve) => { finishListRead = resolve; });
      listSetsMock.mockReturnValueOnce(refetch);
      await user.click(await screen.findByRole("button", { name: "Withdraw certification" }));
      const confirmation = await screen.findByRole("dialog", { name: "Withdraw certification" });
      await user.click(within(confirmation).getByRole("button", { name: "Withdraw certification" }));
      await screen.findByText("Certification is now Draft.");
    }
    const revisionBeforePromotion = useModelEditorStore.getState().currentRevision;
    await user.click(await screen.findByRole("combobox", { name: "Certification status" }));
    await user.click(screen.getByRole("option", { name: label }));
    await user.click(screen.getByRole("button", { name: "Update" }));
    const undo = await screen.findByRole("button", { name: "Undo" });
    if (finishListRead) await act(async () => finishListRead([saved]));
    expect([saved.certification_status, published]).toEqual([status, status]);

    await user.click(undo);
    const redo = screen.getByRole("button", { name: "Redo" });
    await waitFor(() => expect(redo).not.toBeDisabled());
    expect([saved.certification_status, published]).toEqual([initialDraft, originalPublication]);
    expect(useModelEditorStore.getState().currentRevision).toBe(revisionBeforePromotion + (editsDefinition ? 1 : 0));
    if (editsDefinition) {
      expect(saved.description).toBe("Edited definition");
      await user.click(undo);
      await waitFor(() => expect(useModelEditorStore.getState().isDirty).toBe(false));
      expect(saved.description).toBeNull();
      expect([saved.certification_status, published]).toEqual(["shared", "shared"]);
      await user.click(redo);
      await waitFor(() => expect(saved.description).toBe("Edited definition"));
      expect([saved.certification_status, published]).toEqual(["shared", "shared"]);
      expect(useModelEditorStore.getState().isDirty).toBe(true);
    } else {
      expect(undo).toBeDisabled();
    }
    await user.click(redo);
    await waitFor(() => expect(redo).toBeDisabled());
    expect([saved.certification_status, published]).toEqual([status, status]);
  });

  it.each(["shared", "certified"])("undoes and redoes automatic draft demotion from %s", async (status) => {
    let saved = { ...SAMPLE_SETS[1], list_type: "advanced_mdx", certification_status: status };
    const historyVersion = 1;
    listSetsMock.mockImplementation(async () => [saved]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    useModelEditorStore.getState().setModel({
      modelId: "model-1", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null,
    });
    updateSetMock.mockImplementation(async (_project, _model, _id, patch: NamedSetUpdate) => {
      const { certification_replay, ...definition } = patch;
      const before = saved.certification_status;
      const previousRevision = saved.description ?? "original";
      if (certification_replay && certification_replay.expected_history_version !== historyVersion) {
        throw new Error("Certification history changed since the edit");
      }
      if (certification_replay && certification_replay.expected_definition_revision !== previousRevision) {
        throw new Error("Named set definition changed since the certification edit");
      }
      saved = {
        ...saved,
        ...definition,
        certification_status: certification_replay?.draft_status ?? "draft",
      } as typeof saved;
      if (isApplyingHistory()) return saved;
      useModelEditorStore.getState().markDirty();
      return {
        ...saved,
        definition_certification_change: {
          before: {
            draft_status: before,
            expected_history_version: historyVersion,
            expected_definition_revision: saved.description,
          },
          after: {
            draft_status: saved.certification_status,
            expected_history_version: historyVersion,
            expected_definition_revision: previousRevision,
          },
        },
      };
    });
    renderPanel(true);

    const user = userEvent.setup();
    await user.click(await screen.findByText("Edit"));
    await user.type(screen.getByRole("textbox", { name: /Description/ }), "Edited definition");
    await user.click(screen.getByRole("button", { name: "Update" }));
    const undo = await screen.findByRole("button", { name: "Undo" });
    expect([saved.description, saved.certification_status]).toEqual(["Edited definition", "draft"]);

    await user.click(undo);
    const redo = screen.getByRole("button", { name: "Redo" });
    await waitFor(() => expect(redo).not.toBeDisabled());
    expect([saved.description, saved.certification_status]).toEqual([null, status]);
    expect(useModelEditorStore.getState().isDirty).toBe(false);

    await user.click(redo);
    await waitFor(() => expect(redo).toBeDisabled());
    expect([saved.description, saved.certification_status]).toEqual(["Edited definition", "draft"]);
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });

  it.each(["completed", "pending"] as const)(
    "keeps a %s withdrawal scoped to the original editor",
    async (withdrawal) => {
      const certified = { ...SAMPLE_SETS[1], list_type: "advanced_mdx", certification_status: "certified" };
      const draft = { ...certified, certification_status: "draft" };
      listSetsMock.mockResolvedValue([certified]);
      listDimsMock.mockResolvedValue(SAMPLE_DIMS);
      let finishWithdrawal!: (result: typeof draft) => void;
      updateSetMock.mockReturnValue(new Promise<typeof draft>((resolve) => { finishWithdrawal = resolve; }));
      renderPanel();

      const user = userEvent.setup();
      await user.click(await screen.findByText("Edit"));
      await user.click(screen.getByRole("tab", { name: "Governance" }));
      await user.click(await screen.findByRole("button", { name: "Withdraw certification" }));
      const confirmation = await screen.findByRole("dialog", { name: "Withdraw certification" });
      await user.click(within(confirmation).getByRole("button", { name: "Withdraw certification" }));
      await waitFor(() => expect(updateSetMock).toHaveBeenCalledTimes(1));
      if (withdrawal === "completed") {
        await act(async () => finishWithdrawal(draft));
        await screen.findByText("Certification is now Draft.");
      }

      const editor = await screen.findByRole("dialog", { name: /Edit Named Set/ });
      await user.click(within(editor).getByRole("button", { name: "Cancel" }));
      if (withdrawal === "pending") {
        await user.click(await screen.findByRole("button", { name: "From template" }));
        const gallery = await screen.findByRole("dialog", { name: "Named Set Templates" });
        await user.click(within(gallery).getAllByText("Use template")[0]);
      } else {
        await user.click(await screen.findByRole("button", { name: "Add Set" }));
      }
      await user.click(await screen.findByRole("tab", { name: "Governance" }));
      const status = screen.getByRole("combobox", { name: "Certification status" });
      if (withdrawal === "pending") {
        await user.click(status);
        await user.click(screen.getByRole("option", { name: "Shared" }));
        const listReads = listSetsMock.mock.calls.length;
        await act(async () => finishWithdrawal(draft));
        await waitFor(() => expect(listSetsMock).toHaveBeenCalledTimes(listReads + 1));
        expect(status).toHaveTextContent("Shared");
      } else {
        expect(status).toHaveTextContent("Draft");
      }
      expect(screen.queryByText("Certification is now Draft.")).toBeNull();
    },
  );

  it("shows deprecated warning banner on deprecated named set card", async () => {
    const deprecatedSets = [{ ...SAMPLE_SETS[0], certification_status: "deprecated" }];
    listSetsMock.mockResolvedValue(deprecatedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    await waitFor(() => {
      expect(screen.getByText(/This named set is deprecated/)).toBeTruthy();
    });
  });

  it("offers certification for a deprecated publication with a certified draft", async () => {
    listSetsMock.mockResolvedValue([{
      ...SAMPLE_SETS[0], published_certification_status: "deprecated",
    }]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    versionsMock.mockResolvedValue([]);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderPanel(false, qc);

    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("tab", { name: /History/ }));

    expect(screen.getByRole("button", { name: "Certify" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Deprecate" })).toBeNull();

    listSetsMock.mockResolvedValue([{
      ...SAMPLE_SETS[0], published_certification_status: "certified",
    }]);
    modelAccess.deployedVersion = "v2";
    await act(async () => { await qc.invalidateQueries({ queryKey: ["models", "proj-1", "model-1"] }); });

    expect(await screen.findByRole("button", { name: "Deprecate" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Certify" })).toBeNull();
  });

  it("History tab shows Revert button on version rows", async () => {
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    versionsMock.mockResolvedValue([
      {
        id: "v1",
        version_number: 1,
        changed_by: "admin@test.com",
        changed_at: "2026-05-20T14:00:00Z",
        change_summary: "Certified",
        snapshot: {},
      },
    ]);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByText("Top Customers")).toBeTruthy());

    const editButtons = screen.getAllByText("Edit");
    await user.click(editButtons[0]);
    await user.click(screen.getByRole("tab", { name: /History/ }));
    await waitFor(() => {
      expect(screen.getByText("Revert")).toBeTruthy();
    });
  });

  // ---- Tessallite Named Lists tests ----

  it("shows path badges on all named set cards", async () => {
    const mixedSets = [...SAMPLE_SETS, SAMPLE_SQL_FIXED_SET];
    listSetsMock.mockResolvedValue(mixedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // MDX sets should show XMLA / Excel badge
    const ns1Badge = screen.getByTestId("path-badge-ns1");
    expect(ns1Badge.textContent).toBe("XMLA / Excel");
    const ns2Badge = screen.getByTestId("path-badge-ns2");
    expect(ns2Badge.textContent).toBe("XMLA / Excel");
  });

  it("shows SQL / JDBC / REST badge for sql_fixed set when viewing tessallite tab", async () => {
    const mixedSets = [...SAMPLE_SETS, SAMPLE_SQL_FIXED_SET];
    listSetsMock.mockResolvedValue(mixedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // Switch to Tessallite tab
    const kindSelector = screen.getByTestId("kind-selector");
    const tessButton = within(kindSelector).getByText("Tessallite Named Lists");
    await user.click(tessButton);

    await waitFor(() => {
      expect(screen.getByText("Active Channels")).toBeTruthy();
    });
    const ns3Badge = screen.getByTestId("path-badge-ns3");
    expect(ns3Badge.textContent).toBe("SQL / JDBC / REST");
  });

  it("kind selector filters the list by MDX vs Tessallite", async () => {
    const mixedSets = [...SAMPLE_SETS, SAMPLE_SQL_FIXED_SET];
    listSetsMock.mockResolvedValue(mixedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // Default = MDX: should show MDX sets, not sql_fixed
    expect(screen.queryByText("Active Channels")).toBeNull();

    // Switch to Tessallite
    const kindSelector = screen.getByTestId("kind-selector");
    await user.click(within(kindSelector).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByText("Active Channels")).toBeTruthy();
    });
    // MDX sets should not be visible
    expect(screen.queryByText("Top Customers")).toBeNull();
  });

  it("member editor adds string members and deduplicates", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    // Switch to Tessallite
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-input")).toBeTruthy();
    });

    const input = screen.getByTestId("tess-member-input");

    // Add first member
    await user.type(input, "online");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("1 / 1000");
    });

    // Add second member
    await user.type(input, "retail");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("2 / 1000");
    });

    // Try adding duplicate — should show error, count stays at 2
    await user.type(input, "online");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByText(/"online" is already in the list/)).toBeTruthy();
    });
    expect(screen.getByTestId("tess-member-count").textContent).toContain("2 / 1000");
  });

  it("member editor validates numbers when data_type is number", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    // Switch to Tessallite
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });

    // Switch data type to number
    const dataTypeSelect = screen.getByLabelText("Data type");
    await user.click(dataTypeSelect);
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Number" })).toBeTruthy();
    });
    await user.click(screen.getByRole("option", { name: "Number" }));

    // Type a non-numeric value
    const input = screen.getByTestId("tess-member-input");
    await user.type(input, "abc");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByText(/"abc" is not a valid number/)).toBeTruthy();
    });

    // Infinity parses as a JavaScript number but is not a member value.
    await user.clear(input);
    await user.type(input, "Infinity");
    await user.keyboard("{Enter}");
    await waitFor(() => {
      expect(screen.getByText(/"Infinity" is not a valid number/)).toBeTruthy();
    });
    expect(screen.getByTestId("tess-member-count").textContent).toContain("0 / 1000");

    // Type a valid number
    await user.clear(input);
    await user.type(input, "42");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("1 / 1000");
    });
  });

  it("member editor supports CSV paste import", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    // Switch to Tessallite
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-paste-input")).toBeTruthy();
    });

    const pasteInput = screen.getByTestId("tess-paste-input");
    await user.click(pasteInput);
    await user.paste("online, retail, wholesale, online");

    // Click import
    await user.click(screen.getByText("Import"));

    // Should have 3 members (deduped)
    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("3 / 1000");
    });
  });

  it("member editor removes individual members", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-paste-input")).toBeTruthy();
    });

    // Add members via paste
    const pasteInput = screen.getByTestId("tess-paste-input");
    await user.click(pasteInput);
    await user.paste("alpha, beta, gamma");
    await user.click(screen.getByText("Import"));

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("3 / 1000");
    });

    // Remove first member via delete button
    const memberList = screen.getByTestId("tess-member-list");
    const removeButtons = within(memberList).getAllByRole("button");
    await user.click(removeButtons[0]);

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("2 / 1000");
    });
  });

  it("Tessallite preview tab shows IN fragment and usage snippet", async () => {
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    createSetMock.mockResolvedValue({ id: "channels" });
    renderPanel();

    const user = userEvent.setup();
    await user.click(screen.getByText("Add Set"));

    // Switch to Tessallite
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));

    // Fill in name and dimension on Basics tab
    const nameField = screen.getByLabelText("Name");
    await user.type(nameField, "channels");

    // Go to Rule tab and add members
    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });

    // Select dimension
    const dimSelect = screen.getByLabelText("Dimension");
    await user.click(dimSelect);
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Customer" })).toBeTruthy();
    });
    await user.click(screen.getByRole("option", { name: "Customer" }));

    // Add members
    const pasteInput = screen.getByTestId("tess-paste-input");
    await user.click(pasteInput);
    await user.paste("online, retail");
    await user.click(screen.getByText("Import"));

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-count").textContent).toContain("2 / 1000");
    });

    // Go to Preview tab
    await user.click(screen.getByRole("tab", { name: "Preview" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-preview")).toBeTruthy();
    });

    // Check IN fragment
    const inFragment = screen.getByTestId("tess-in-fragment");
    expect(inFragment.textContent).toBe("IN ('online', 'retail')");

    // Check usage snippet
    const snippet = screen.getByTestId("tess-usage-snippet");
    expect(snippet.textContent).toBe("WHERE Customer IN (@channels)");

    // Check member count
    expect(screen.getByText("2 members")).toBeTruthy();

    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await user.click(screen.getByRole("button", { name: "Add empty text" }));
    await user.click(screen.getByRole("button", { name: "Add SQL NULL" }));
    await user.click(screen.getByRole("tab", { name: "Preview" }));
    expect(screen.getByText("4 members")).toBeVisible();
    expect(within(screen.getByTestId("tess-preview")).getByText("empty string")).toBeVisible();
    expect(within(screen.getByTestId("tess-preview")).getByText("NULL")).toBeVisible();
    expect(screen.queryByTestId("tess-in-fragment")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(createSetMock).toHaveBeenCalledWith(
      "proj-1", "model-1", expect.objectContaining({
        builder_definition: expect.objectContaining({ members: ["online", "retail", "", null] }),
      }),
    ));
  });

  it("shows pending-deploy indicator for sql_fixed sets when model needs deploy", async () => {
    mockNeedsSaveOrDeploy.mockReturnValue(true);
    const mixedSets = [...SAMPLE_SETS, SAMPLE_SQL_FIXED_SET];
    listSetsMock.mockResolvedValue(mixedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // Switch to Tessallite tab to see the sql_fixed set
    const kindSelector = screen.getByTestId("kind-selector");
    await user.click(within(kindSelector).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByText("Active Channels")).toBeTruthy();
    });

    // Pending deploy indicator should appear on the sql_fixed set
    expect(screen.getByTestId("pending-deploy-ns3")).toBeTruthy();
  });

  it("does not show pending-deploy indicator when model is deployed", async () => {
    mockNeedsSaveOrDeploy.mockReturnValue(false);
    const mixedSets = [...SAMPLE_SETS, SAMPLE_SQL_FIXED_SET];
    listSetsMock.mockResolvedValue(mixedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // Switch to Tessallite tab
    const kindSelector = screen.getByTestId("kind-selector");
    await user.click(within(kindSelector).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByText("Active Channels")).toBeTruthy();
    });

    // No pending deploy indicator
    expect(screen.queryByTestId("pending-deploy-ns3")).toBeNull();
  });

  it("edit dialog for sql_fixed set opens in tessallite kind with pre-filled members", async () => {
    // Bug-18498: a restored list can carry a name that a new list may not have.
    listSetsMock.mockResolvedValue([{ ...SAMPLE_SQL_FIXED_SET, name: "Top 10 Channels by Volume" }]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();

    // Must switch to Tessallite tab first since the set is sql_fixed
    await waitFor(() => {
      expect(screen.getByTestId("kind-selector")).toBeTruthy();
    });
    const kindSelector = screen.getByTestId("kind-selector");
    await user.click(within(kindSelector).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByText("Active Channels")).toBeTruthy();
    });

    const editButton = screen.getByText("Edit");
    await user.click(editButton);

    await waitFor(() => {
      expect(screen.getByText("Edit Named List")).toBeTruthy();
    });
    const existingName = screen.getByDisplayValue("Top 10 Channels by Volume");
    expect(existingName).toBeDisabled();
    expect(existingName).toHaveAttribute("aria-invalid", "false");

    // Go to Rule tab — should show member editor, not MDX list type selector
    await user.click(screen.getByRole("tab", { name: "List Rule" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });

    // Members should be pre-populated
    expect(screen.getByTestId("tess-member-count").textContent).toContain("3 / 1000");
  });

  it("Add Set button from Tessallite drawer tab opens dialog in Tessallite kind", async () => {
    const mixedSets = [...SAMPLE_SETS, SAMPLE_SQL_FIXED_SET];
    listSetsMock.mockResolvedValue(mixedSets);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // Switch drawer to Tessallite
    const kindSelector = screen.getByTestId("kind-selector");
    await user.click(within(kindSelector).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByText("Active Channels")).toBeTruthy();
    });

    // Click Add Set — should open with Tessallite kind pre-selected
    await user.click(screen.getByText("Add Set"));
    await waitFor(() => {
      expect(screen.getByTestId("dialog-kind-selector")).toBeTruthy();
    });

    // The Tessallite toggle should be active in the dialog
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    const tessButton = within(dialogKind).getByText("Tessallite Named Lists");
    expect(tessButton.getAttribute("aria-pressed")).toBe("true");

    // Verify Rule tab shows member editor (not MDX list type selector)
    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });
  });

  it("shows empty-kind message when no sets match selected kind", async () => {
    // Only MDX sets, no sql_fixed
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    const user = userEvent.setup();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    // Switch to Tessallite — no sql_fixed sets exist
    const kindSelector = screen.getByTestId("kind-selector");
    await user.click(within(kindSelector).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByTestId("kind-empty")).toBeTruthy();
    });
    expect(screen.getByText("No named sets of this type.")).toBeTruthy();
  });

  it("saves exact numeric member keys from typing and paste", async () => {
    const user = userEvent.setup();
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    createSetMock.mockResolvedValue({ id: "new-2" });
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    await user.click(screen.getByText("Add Set"));

    // Switch to Tessallite kind
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));

    // Fill name
    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.paste("my_number_list");

    // Go to Rule tab
    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });

    // Select dimension
    const dimSelect = screen.getByLabelText("Dimension");
    await user.click(dimSelect);
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Customer" })).toBeTruthy();
    });
    await user.click(screen.getByRole("option", { name: "Customer" }));

    // Switch data type to Number
    const dataTypeSelect = screen.getByLabelText("Data type");
    await user.click(dataTypeSelect);
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Number" })).toBeTruthy();
    });
    await user.click(screen.getByRole("option", { name: "Number" }));

    // Add numeric members
    const memberInput = screen.getByTestId("tess-member-input");
    await user.click(memberInput);
    await user.paste("12345678901234567890");
    await user.keyboard("{Enter}");
    const pasteInput = screen.getByTestId("tess-paste-input");
    await user.click(pasteInput);
    await user.paste("12345678901234567891, 0.10000000000000000001, 12345678901234567890.0");
    await user.click(screen.getByRole("button", { name: "Import" }));

    expect(screen.getByTestId("tess-member-count")).toHaveTextContent("3 / 1000");

    // Create button should be enabled
    const createBtn = screen.getByRole("button", { name: "Create" });
    expect(createBtn).not.toBeDisabled();

    await user.click(createBtn);

    await waitFor(() => {
      expect(createSetMock).toHaveBeenCalled();
    });

    const payload = createSetMock.mock.calls[0][2];
    expect(payload.name).toBe("my_number_list");
    expect(payload.list_type).toBe("sql_fixed");
    expect(payload.builder_definition).toEqual({
      type: "fixedMembers",
      dimension: "Customer",
      column_id: "col-1",
      data_type: "number",
      members: ["12345678901234567890", "12345678901234567891", "0.10000000000000000001"],
    });
  });

  it("disables Create button when Tessallite list has no dimension or members", async () => {
    const user = userEvent.setup();
    listSetsMock.mockResolvedValue(SAMPLE_SETS);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();
    await waitFor(() => {
      expect(screen.getByText("Top Customers")).toBeTruthy();
    });

    await user.click(screen.getByText("Add Set"));

    // Switch to Tessallite kind
    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));

    // Fill name so only the rule is missing
    const nameInput = screen.getByLabelText("Name");
    await user.clear(nameInput);
    await user.paste("incomplete_list");

    // Create button should be disabled (no dimension, no members)
    const createBtn = screen.getByRole("button", { name: "Create" });
    expect(createBtn).toBeDisabled();
  });

  it("shows definition type selector on Tessallite Rule tab", async () => {
    const user = userEvent.setup();
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();
    await waitFor(() => expect(screen.getByText("Add Set")).toBeTruthy());
    await user.click(screen.getByText("Add Set"));

    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));

    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });

    expect(screen.getByTestId("tess-definition-type")).toBeTruthy();
  });

  it("shows sql_query editor when Free-hand SQL definition type is selected", async () => {
    const user = userEvent.setup();
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();
    await waitFor(() => expect(screen.getByText("Add Set")).toBeTruthy());
    await user.click(screen.getByText("Add Set"));

    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));

    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-definition-type")).toBeTruthy();
    });

    // Switch to Free-hand SQL
    const defTypeSelect = within(screen.getByTestId("tess-definition-type")).getByRole("combobox");
    await user.click(defTypeSelect);
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Free-hand SQL" })).toBeTruthy();
    });
    await user.click(screen.getByRole("option", { name: "Free-hand SQL" }));

    await waitFor(() => {
      expect(screen.getByTestId("tess-sql-query")).toBeTruthy();
    });
  });

  it("shows save-first message for dynamic types in create mode", async () => {
    const user = userEvent.setup();
    listSetsMock.mockResolvedValue([]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();
    await waitFor(() => expect(screen.getByText("Add Set")).toBeTruthy());
    await user.click(screen.getByText("Add Set"));

    const dialogKind = screen.getByTestId("dialog-kind-selector");
    await user.click(within(dialogKind).getByText("Tessallite Named Lists"));

    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-definition-type")).toBeTruthy();
    });

    // Switch to Top N
    const defTypeSelect = within(screen.getByTestId("tess-definition-type")).getByRole("combobox");
    await user.click(defTypeSelect);
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Top N" })).toBeTruthy();
    });
    await user.click(screen.getByRole("option", { name: "Top N" }));

    // Should show save-first message (no refresh button in create mode)
    await waitFor(() => {
      expect(screen.getByText("Save this list first, then use Refresh to compute members from the source data.")).toBeTruthy();
    });
  });

  it.each([null, "2026-01-02T00:00:00Z"])("opens a calculated list with refresh timestamp %s", async (lastRefreshedAt) => {
    const user = userEvent.setup();
    const sqlFixedTopN = {
      id: "ns-topn",
      name: "top_accounts",
      display_name: "Top Accounts",
      description: "",
      display_folder: "",
      scope: 2,
      expression: "",
      dimensions: null,
      builder_definition: {
        type: "topN",
        entity: "Customer",
        measure: "Revenue",
        count: 10,
        direction: "top" as const,
        data_type: "string" as const,
        last_refreshed_at: lastRefreshedAt,
      },
      list_type: "sql_fixed",
      certification_status: "draft",
      replacement_id: null,
      owner_user_id: null,
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
    };
    listSetsMock.mockResolvedValue([sqlFixedTopN]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    renderPanel();

    // Wait for loading to complete, then switch to Tessallite tab
    await waitFor(() => {
      expect(screen.getByTestId("kind-selector")).toBeTruthy();
    });
    const kindToggle = screen.getByTestId("kind-selector");
    await user.click(within(kindToggle).getByText("Tessallite Named Lists"));

    // Now the sql_fixed item should be visible
    await waitFor(() => {
      expect(screen.getByText("Top Accounts")).toBeTruthy();
    });
    const editBtn = screen.getByText("Edit");
    await user.click(editBtn);

    await waitFor(() => {
      expect(screen.getByText("Edit Named List")).toBeTruthy();
    });

    // Go to Rule tab
    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-member-editor")).toBeTruthy();
    });

    await waitFor(() => {
      expect(screen.getByTestId("tess-refresh-btn")).toBeTruthy();
    });
    expect(Boolean(screen.queryByTestId("tess-empty-dynamic"))).toBe(lastRefreshedAt === null);

    previewMock.mockImplementation(async (_p, _m, _id, scope) => {
      const members = scope?.deployedVersionId ? ["Published"] : ["O'Brien", "Public"];
      return {
        items: members.map((value, i) => ({ordinal: i + 1, caption: value, key: value})),
        total_count: members.length,
        truncated: false,
        warnings: [],
      };
    });
    await user.click(screen.getByRole("tab", { name: "Preview" }));
    expect(await screen.findByText("2 members")).toBeVisible();
    expect(screen.getByTestId("tess-in-fragment")).toHaveTextContent("IN ('O''Brien', 'Public')");

    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByTestId("tess-in-fragment")).toHaveTextContent("IN ('Published')"));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: null}));
  });

  it("refresh updates draft members and vintage and explains that queries require Save and Deploy", async () => {
    const refreshMock = vi.fn().mockResolvedValue({
      id: "ns-dyn-1",
      deploy_required: true,
      name: "TopAccounts",
      display_name: "Top Accounts",
      list_type: "sql_fixed",
      builder_definition: {
        type: "topN",
        entity: "Customer",
        count: 5,
        measure: "Revenue",
        direction: "top",
        data_type: "string",
        members: ["Alice", "Bob", "Charlie"],
      },
      trust_meta: {
        last_refreshed_at: "2026-07-21T12:00:00Z",
        source_system: "postgresql",
        owner: "owner@example.com",
      },
      expression: "",
      certification_status: "draft",
    });
    const { namedSetsApi: apiMock } = await import("../../api/client");
    apiMock.refresh = refreshMock;

    const user = userEvent.setup();

    const DYNAMIC_SET = {
      id: "ns-dyn-1",
      name: "TopAccounts",
      display_name: "Top Accounts",
      description: null,
      display_folder: null,
      scope: 2,
      expression: "",
      dimensions: null,
      list_type: "sql_fixed",
      certification_status: "draft",
      owner_user_id: null,
      builder_definition: {
        type: "topN",
        entity: "Customer",
        count: 5,
        measure: "Revenue",
        direction: "top",
        data_type: "string",
        members: [],
      },
      trust_meta: {
        last_refreshed_at: null,
        source_system: "postgresql",
        owner: "owner@example.com",
      },
      created_at: "2026-01-01",
      updated_at: "2026-01-01",
    };

    listSetsMock.mockResolvedValue([DYNAMIC_SET]);
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);

    renderPanel();

    // Switch to Tessallite tab
    await waitFor(() => {
      expect(screen.getByTestId("kind-selector")).toBeTruthy();
    });
    const kindToggle = screen.getByTestId("kind-selector");
    await user.click(within(kindToggle).getByText("Tessallite Named Lists"));

    await waitFor(() => {
      expect(screen.getByText("Top Accounts")).toBeTruthy();
    });
    await user.click(screen.getByText("Edit"));

    await waitFor(() => {
      expect(screen.getByText("Edit Named List")).toBeTruthy();
    });

    // Go to Rule tab
    await user.click(screen.getByRole("tab", { name: "List Rule" }));
    await waitFor(() => {
      expect(screen.getByTestId("tess-refresh-btn")).toBeTruthy();
    });

    expect(screen.getByTestId("tess-refresh-deploy-notice").textContent).toBe(
      "Refresh updates draft members only. Queries keep the deployed membership until you Save and Deploy the model.",
    );

    // Click refresh
    await user.click(screen.getByTestId("tess-refresh-btn"));

    // After refresh, members should be rendered
    await waitFor(() => {
      expect(screen.getByTestId("tess-computed-members")).toBeTruthy();
    });
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.getByText("Bob")).toBeTruthy();
    expect(screen.getByText("Charlie")).toBeTruthy();
    expect(screen.getByTestId("tess-last-refreshed").textContent).toContain(
      "Last refreshed:",
    );
    expect(screen.getByTestId("tess-refresh-deploy-notice").textContent).toBe(
      "Draft members refreshed. Save and Deploy the model to use them in queries.",
    );
  });

});
describe("Named Set current owner actions", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    deleteSetMock.mockReset();
    updateSetMock.mockReset();
    listDimsMock.mockResolvedValue(SAMPLE_DIMS);
    listNqMock.mockResolvedValue([]);
    validateMock.mockReset().mockResolvedValue({is_valid: true, errors: [], warnings: []});
    listSetsMock.mockImplementation(async (_p, _m, _deployed, scope) =>
      scope?.factGroupId === "cost" ? [] : SAMPLE_SETS);
  });

  it("keeps inspected excluded rows gray and prevents an old confirmation from deleting after a switch", async () => {
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    const card = screen.getByText("Top Customers").closest(".MuiCard-root")!;
    await waitFor(() => expect(within(card as HTMLElement).getByRole("button", {name: "Delete"})).not.toBeDisabled());
    await userEvent.click(within(card as HTMLElement).getByRole("button", {name: "Delete"}));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "cost"}));
    const confirmation = screen.getByRole("dialog");
    await userEvent.click(within(confirmation).getByRole("button", {name: "Delete"}));
    expect(deleteSetMock).not.toHaveBeenCalled();
    await waitFor(() => expect(card).toHaveAttribute("aria-disabled", "true"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(within(card as HTMLElement).getByRole("button", {name: "Edit"})).toBeDisabled();
  });

  it.each([
    ["a template", "{[Customer Name].[Customer Name].&[C001]}", true],
    ["an empty editor", "{[Customer Name].[Customer Name].&[C001]}", true],
    ["a template", "{[Unknown].[Unknown].Members}", false],
  ] as const)("admits Advanced MDX authored from %s only through the governed validation: %s", async (start, expression, valid) => {
    createSetMock.mockReset().mockResolvedValue({ id: "new" });
    validateMock.mockImplementation(async () => valid
      ? { is_valid: true, errors: [], warnings: [] }
      : { is_valid: false, errors: ["Unknown dimension [Unknown]"], warnings: [] });
    const user = userEvent.setup();
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    if (start === "a template") {
      await user.click(await screen.findByRole("button", { name: "From template" }));
      const gallery = await screen.findByRole("dialog", { name: "Named Set Templates" });
      await user.click(within(gallery).getByRole("button", { name: /Top 20 Customers/ }));
      await user.click(screen.getByRole("tab", { name: "List Rule" }));
    } else {
      await user.click(screen.getByText("Add Set"));
      await user.clear(screen.getByLabelText("Name"));
      await user.paste("top_20_customers");
      await user.click(screen.getByRole("tab", { name: "List Rule" }));
      await user.click(screen.getByRole("combobox", { name: "List type" }));
      await user.click(screen.getByRole("option", { name: "Advanced MDX" }));
    }
    const editor = screen.getByRole("textbox", { name: "MDX expression" });
    await user.clear(editor);
    await user.click(editor);
    await user.paste(expression);
    const create = screen.getByRole("button", { name: "Create" });
    await waitFor(() => expect(create).toBeEnabled());
    await user.click(create);
    await waitFor(() => expect(validateMock).toHaveBeenCalledWith("proj-1", "model-1",
      expect.objectContaining({ list_type: "advanced_mdx", expression }),
      expect.objectContaining({ factGroupId: "sales" })));
    if (valid) {
      await waitFor(() => expect(createSetMock).toHaveBeenCalledWith("proj-1", "model-1",
        expect.objectContaining({ name: "top_20_customers", list_type: "advanced_mdx", expression })));
    } else {
      expect(await screen.findByText("Unknown dimension [Unknown]")).toBeInTheDocument();
      expect(createSetMock).not.toHaveBeenCalled();
    }
  });

  it("forwards selected scope to draft validation and refuses its mutation when the real owner refuses", async () => {
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    await waitFor(() => expect(listSetsMock).toHaveBeenCalledWith("proj-1", "model-1", false, expect.objectContaining({factGroupId: "sales"})));
    const card = screen.getByText("Top Customers").closest(".MuiCard-root")!;
    await userEvent.click(within(card as HTMLElement).getByRole("button", {name: "Edit"}));
    validateMock.mockResolvedValue({is_valid: false, errors: ["Definition outside group"], warnings: []});
    const dialog = screen.getByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", {name: "Update"}));
    await waitFor(() => expect(validateMock).toHaveBeenCalledWith("proj-1", "model-1",
      expect.objectContaining({builder_definition: expect.anything(), list_type: "dynamic_top_n"}),
      expect.objectContaining({factGroupId: "sales"})));
    expect(updateSetMock).not.toHaveBeenCalled();
    expect(await screen.findByText("Definition outside group")).toBeInTheDocument();
  });
});
