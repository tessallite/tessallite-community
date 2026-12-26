import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, within, act, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import en, { I18nContext, loadLocale } from "../../i18n";

const listMock = vi.fn();
const approveMock = vi.fn();
const approveBulkMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const deleteBulkMock = vi.fn();
const bootstrapMock = vi.fn();
const importMock = vi.fn();
const publicPolicyMock = vi.fn();
const setPublicPolicyMock = vi.fn();
const modelAccess = { canAdmin: false };
const scopeState = vi.hoisted(() => ({scoped: false, ready: true, key: "auto",
  allowed: new Set<string>(), scope: {personaId: "p", factGroupId: "g", deployedVersionId: "v",
    principalKey: "test", modelPersonas: {other: "op"}, modelFactGroups: {other: "og"}}}));
vi.mock("../../api/hooks", () => ({
  useModel: () => ({ data: { caller_can_admin: modelAccess.canAdmin } }),
  useTargetAvailability: () => ({
    scoped: scopeState.scoped, ready: scopeState.ready, contextKey: scopeState.key,
    working: {scope: scopeState.scope},
    reason: (kind: string, id: string) => !scopeState.scoped || scopeState.allowed.has(kind + ":" + id) ? "" : "Unavailable in current scope",
    assertAvailable: (kind: string, id: string) => {
      if (scopeState.scoped && (!scopeState.ready || !scopeState.allowed.has(kind + ":" + id)))
        throw new Error("Unavailable in current scope");
    },
    assertCurrent: (key: string) => {
      if (key !== scopeState.key || !scopeState.ready) throw new Error("Working context changed");
    },
  }),
}));

vi.mock("../../api/client", () => ({
  glossaryApi: {
    list: (...args: unknown[]) => listMock(...args),
    bootstrap: (...args: unknown[]) => bootstrapMock(...args),
    bootstrapJobStatus: vi.fn(),
    approve: (...args: unknown[]) => approveMock(...args),
    approveBulk: (...args: unknown[]) => approveBulkMock(...args),
    reject: vi.fn(),
    delete: (...args: unknown[]) => deleteMock(...args),
    deleteBulk: (...args: unknown[]) => deleteBulkMock(...args),
    update: (...args: unknown[]) => updateMock(...args),
    create: vi.fn(),
    importCsv: (...args: unknown[]) => importMock(...args),
    share: vi.fn(),
    publicPolicy: (...args: unknown[]) => publicPolicyMock(...args),
    setPublicPolicy: (...args: unknown[]) => setPublicPolicyMock(...args),
    revokeShareTokens: vi.fn(),
    regenerateShareToken: vi.fn(),
  },
}));

import GlossaryPanel from "./GlossaryPanel";

const ENTRY = {
  id: "entry-1",
  model_id: "model-1",
  term: "Country",
  definition: "Customer country",
  context_notes: null,
  source: "llm",
  status: "pending_review",
  version: 1,
  superseded_by: null,
  created_by: null,
  proposed_is_hidden: false,
  visibility: "review",
  confidence: "medium",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  sample_values: ["APAC", "EMEA"],
  synonyms: [],
  attachments: [],
};

function renderPanel(messages: Record<string, string> = en) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const panel = () => (
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
        <MemoryRouter initialEntries={["/projects/proj-1/models/model-1"]}>
          <Routes>
            <Route
              path="/projects/:projectId/models/:modelId"
              element={<GlossaryPanel />}
            />
          </Routes>
        </MemoryRouter>
      </I18nContext.Provider>
    </QueryClientProvider>
  );
  const view = render(panel());
  return {...view, rerenderPanel: () => view.rerender(panel())};
}

describe("GlossaryPanel", () => {
  beforeEach(() => {
    listMock.mockReset();
    approveMock.mockReset();
    approveBulkMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    deleteBulkMock.mockReset();
    bootstrapMock.mockReset();
    importMock.mockReset();
    publicPolicyMock.mockReset();
    setPublicPolicyMock.mockReset();
    modelAccess.canAdmin = false;
    scopeState.scoped = false; scopeState.ready = true; scopeState.key = "auto";
    scopeState.allowed.clear(); scopeState.scope.factGroupId = "g";
    // F-026-04: glossary mutation controls now require an editor role.
    window.localStorage.setItem("user_role", "modeler");
  });

  afterEach(() => {
    window.localStorage.removeItem("user_role");
  });

  it("reports a failed load and lets the modeller retry for the actual entries", async () => {
    listMock.mockRejectedValueOnce(new Error("Unavailable")).mockResolvedValueOnce([ENTRY]);
    renderPanel();
    expect(await screen.findByText("The glossary could not be loaded.")).toBeInTheDocument();
    expect(screen.queryByText(/0 pending/i)).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Country")).toBeInTheDocument();
    expect(screen.queryByText("The glossary could not be loaded.")).not.toBeInTheDocument();
  });

  it.each([
    ["pending_review", /Saving keeps this entry pending review/],
    ["rejected", /Saving keeps this entry rejected/],
  ])("explains the review state before saving %s entries", async (status, warning) => {
    listMock.mockResolvedValue([{ ...ENTRY, status }]);
    renderPanel();
    if (status === "rejected") {
      await userEvent.click(await screen.findByRole("button", { name: /Show 1 rejected/ }));
    }
    await screen.findByText("Country");
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(within(await screen.findByRole("dialog")).getByText(warning)).toBeInTheDocument();
  });

  it("saves the selected audience and clearance for the reviewed definition", async () => {
    modelAccess.canAdmin = true;
    listMock.mockResolvedValue([]);
    publicPolicyMock.mockResolvedValue({
      persona_id: null,
      standalone_clearances: {},
      audiences: [{ id: "public", label: "Public readers" }],
      standalone_entries: [{ id: "term", label: "Reporting period", definition: "A calendar month",
        translations: { fr: { term: "Période" } }, clearance: "reviewed" }],
    });
    setPublicPolicyMock.mockResolvedValue({});
    const user = userEvent.setup();
    renderPanel();

    await user.click(screen.getByRole("button", { name: "Public glossary settings" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(await within(dialog).findByRole("combobox", { name: "Public audience" }));
    await user.click(await screen.findByRole("option", { name: "Public readers" }));
    await user.click(within(dialog).getByRole("checkbox", { name: /Reporting period/ }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Public glossary settings saved.")).toBeInTheDocument();
    expect(setPublicPolicyMock).toHaveBeenCalledWith("proj-1", "model-1", {
      persona_id: "public", standalone_clearances: { term: "reviewed" },
    });
  });

  it("renders sample values returned by the glossary API", async () => {
    listMock.mockResolvedValue([ENTRY]);

    renderPanel();

    await waitFor(() => {
      expect(screen.getByText("Sample values:")).toBeInTheDocument();
    });
    expect(screen.getByText("APAC")).toBeInTheDocument();
    expect(screen.getByText("EMEA")).toBeInTheDocument();
  });

  it("approves all pending entries with one bulk request", async () => {
    listMock.mockResolvedValue([ENTRY]);
    approveBulkMock.mockResolvedValue({ approved_count: 1 });

    renderPanel();
    await screen.findByText("Country");

    await userEvent.click(screen.getByRole("button", { name: /approve all/i }));

    await waitFor(() => {
      expect(approveBulkMock).toHaveBeenCalledTimes(1);
    });
    expect(approveBulkMock).toHaveBeenCalledWith("proj-1", "model-1");
    expect(approveMock).not.toHaveBeenCalled();
    expect(await screen.findByText("Approved 1 entry.")).toBeInTheDocument();
  });

  // Bug-7247: "Hide column" cascades only through dimension/measure/column
  // attachments. A concept-only entry must not offer a checkbox that does
  // nothing; the dialog explains why instead.
  it("does not offer Hide column for a concept-only entry", async () => {
    listMock.mockResolvedValue([
      {
        ...ENTRY,
        attachments: [
          { id: "a1", entry_id: "entry-1", target_type: "concept", target_id: null },
        ],
      },
    ]);

    renderPanel();
    await screen.findByText("Country");
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));

    await screen.findByText("Edit entry");
    expect(screen.queryByLabelText("Hide column")).not.toBeInTheDocument();
    expect(
      screen.getByText(/not attached to a dimension, measure or column/i),
    ).toBeInTheDocument();
  });

  it("offers Hide column when the entry is attached to a dimension", async () => {
    listMock.mockResolvedValue([
      {
        ...ENTRY,
        attachments: [
          {
            id: "a1",
            entry_id: "entry-1",
            target_type: "dimension",
            target_id: "dim-1",
            target_name: "Country",
          },
        ],
      },
    ]);

    renderPanel();
    await screen.findAllByText("Country");
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));

    await screen.findByText("Edit entry");
    expect(screen.getByLabelText("Hide column")).toBeInTheDocument();
    expect(
      screen.queryByText(/not attached to a dimension, measure or column/i),
    ).not.toBeInTheDocument();
  });

  it("uses every declared attachment and explicit eligible bulk IDs, never captions", async () => {
    scopeState.scoped = true; scopeState.key = "g";
    scopeState.allowed.add("dimension:d1");
    const attached = (id: string, term: string, attachments: any[]) => ({...ENTRY, id, term, attachments});
    listMock.mockResolvedValue([
      attached("mixed", "Country", [{target_type: "dimension", target_id: "d1"},
        {target_type: "column", target_id: "c1", target_name: "Country"}]),
      attached("duplicate", "Country", [{target_type: "dimension", target_id: "d2", target_name: "Country"}]),
      attached("allowed", "Region", [{target_type: "dimension", target_id: "d1"}]),
      attached("concept", "General concept", [{target_type: "concept", target_id: null}]),
    ]);
    approveBulkMock.mockResolvedValue({approved_count: 2});
    const view = renderPanel();
    await screen.findByText("Region");
    const unavailable = view.container.querySelectorAll('[aria-disabled="true"]');
    expect(unavailable).toHaveLength(2);
    for (const row of unavailable) {
      expect(within(row as HTMLElement).getByText("Unavailable in current scope")).toBeVisible();
      for (const name of ["Approve", "Edit", "Reject", "Delete"]) {
        const button = within(row as HTMLElement).getByRole("button", {name});
        expect(button).toBeDisabled();
        fireEvent.click(button);
      }
    }
    expect(approveMock).not.toHaveBeenCalled();
    expect(updateMock).not.toHaveBeenCalled();
    expect(deleteMock).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", {name: "Approve eligible"}));
    await waitFor(() => expect(approveBulkMock).toHaveBeenCalledWith(
      "proj-1", "model-1", scopeState.scope, ["allowed", "concept"]));
    expect(bootstrapMock).not.toHaveBeenCalled();
    expect(importMock).not.toHaveBeenCalled();
    expect(screen.getByRole("button", {name: "Bootstrap Glossary"})).toBeDisabled();
    expect(screen.getByRole("button", {name: /import/i})).toBeDisabled();
    expect(screen.getByRole("button", {name: "Share link"})).toBeEnabled();
    scopeState.allowed.add("column:c1");
    scopeState.key = "cost"; scopeState.scope.factGroupId = "cost";
    view.rerenderPanel();
    const mixed = screen.getAllByText("Country").find(el => el.closest('[aria-disabled="false"]'));
    expect(mixed).toBeDefined();
    expect(within(mixed!.closest('[aria-disabled="false"]') as HTMLElement).getByRole("button", {name: "Edit"})).toBeEnabled();
  });

  it("refuses stale edit and delete confirmations without an API call", async () => {
    listMock.mockResolvedValue([ENTRY]);
    const view = renderPanel();
    await screen.findByText("Country");
    await userEvent.click(screen.getByRole("button", {name: "Edit"}));
    const save = screen.getByRole("button", {name: "Save"});
    scopeState.scoped = true; scopeState.key = "changed";
    view.rerenderPanel();
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(updateMock).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", {name: "Cancel"}));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await userEvent.click(screen.getByRole("button", {name: "Delete"}));
    const confirm = within(screen.getByRole("dialog")).getByRole("button", {name: "Delete"});
    scopeState.key = "again"; view.rerenderPanel();
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(deleteMock).not.toHaveBeenCalled();
  });

  it("forwards scope on a qualified edit and discards late history after context changes", async () => {
    scopeState.scoped = true; scopeState.key = "g"; scopeState.allowed.add("column:c1");
    listMock.mockResolvedValue([{...ENTRY, attachments: [{target_type: "column", target_id: "c1"}]}]);
    let settle!: (value: unknown) => void;
    updateMock.mockReturnValue(new Promise(resolve => {settle = resolve;}));
    const history = vi.fn();
    window.addEventListener("canvas-history-action", history);
    try {
      const view = renderPanel();
      await screen.findByText("Country");
      await userEvent.click(screen.getByRole("button", {name: "Edit"}));
      await userEvent.click(screen.getByRole("button", {name: "Save"}));
      await waitFor(() => expect(updateMock).toHaveBeenCalledWith("proj-1", "model-1", "entry-1",
        expect.objectContaining({definition: "Customer country"}), scopeState.scope));
      scopeState.key = "other"; view.rerenderPanel();
      await act(async () => settle({id: "new-version"}));
      expect(history).not.toHaveBeenCalled();
    } finally {window.removeEventListener("canvas-history-action", history);}
  });

  it("confirms only the explicit eligible delete population and blocks a stale bulk confirmation", async () => {
    scopeState.scoped = true; scopeState.key = "g"; scopeState.allowed.add("dimension:d1");
    listMock.mockResolvedValue([{...ENTRY, id: "yes", attachments: [{target_type: "dimension", target_id: "d1"}]},
      {...ENTRY, id: "no", term: "Excluded", attachments: [{target_type: "dimension", target_id: "d2"}]}]);
    const view = renderPanel();
    await screen.findByText("Country");
    await userEvent.click(screen.getByRole("button", {name: "Delete all…"}));
    expect(within(screen.getByRole("dialog")).getByText(/eligible entry \(1\):.*Country/i)).toBeVisible();
    const confirm = within(screen.getByRole("dialog")).getByRole("button", {name: "Delete"});
    scopeState.key = "other"; view.rerenderPanel();
    fireEvent.click(confirm);
    expect(deleteBulkMock).not.toHaveBeenCalled();
  });

  it("discards a late bulk failure and does not start model-wide import from an old dialog", async () => {
    listMock.mockResolvedValue([ENTRY]);
    let fail!: (reason: Error) => void;
    approveBulkMock.mockReturnValue(new Promise((_resolve, reject) => {fail = reject;}));
    const view = renderPanel();
    await screen.findByText("Country");
    await userEvent.click(screen.getByRole("button", {name: "Approve all"}));
    await waitFor(() => expect(approveBulkMock).toHaveBeenCalledWith("proj-1", "model-1"));
    await userEvent.click(screen.getByRole("button", {name: "Import CSV"}));
    await userEvent.type(within(screen.getByRole("dialog")).getByRole("textbox"), "term,description\nA,A definition");
    scopeState.scoped = true; scopeState.key = "new-group";
    view.rerenderPanel();
    const importButton = within(screen.getByRole("dialog")).getByRole("button", {name: "Import"});
    expect(importButton).toBeDisabled();
    fireEvent.click(importButton);
    expect(importMock).not.toHaveBeenCalled();
    await act(async () => fail(new Error("Old bulk request failed")));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", {name: "Cancel"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Approve eligible"})).toBeEnabled());
    expect(screen.queryByText("Old bulk request failed")).not.toBeInTheDocument();
    expect(screen.queryByText("Could not approve the pending entries.")).not.toBeInTheDocument();
  });

  it("records the returned current version ID and all attachments after a qualified edit", async () => {
    scopeState.scoped = true; scopeState.key = "g"; scopeState.allowed.add("column:c1");
    const attachments = [{target_type: "column", target_id: "c1"}];
    listMock.mockResolvedValue([{...ENTRY, proposed_is_hidden: null, attachments}]);
    updateMock.mockResolvedValue({id: "current-version"});
    const history = vi.fn();
    window.addEventListener("canvas-history-action", history);
    try {
      renderPanel();
      await screen.findByText("Country");
      await userEvent.click(screen.getByRole("button", {name: "Edit"}));
      await userEvent.click(screen.getByRole("button", {name: "Save"}));
      await waitFor(() => expect(history).toHaveBeenCalled());
      expect(updateMock.mock.calls[0][3]).not.toHaveProperty("proposed_is_hidden");
      const action = history.mock.calls[0][0].detail.action;
      expect(action).toMatchObject({entity: "glossary", replacesId: "entry-1",
        undo: {id: "current-version", data: {__attachments: attachments}},
        redo: {id: "current-version", data: {__attachments: attachments}}});
      expect(action.undo.data).not.toHaveProperty("proposed_is_hidden");
      expect(action.redo.data).not.toHaveProperty("proposed_is_hidden");
    } finally {window.removeEventListener("canvas-history-action", history);}
  });

  it("formats singular and independent plural counts for CSV imports and bulk deletion", async () => {
    listMock.mockResolvedValue([ENTRY]);
    importMock
      .mockResolvedValueOnce({ created: 1, errors: [], skipped: 0 })
      .mockResolvedValueOnce({ created: 1, errors: ["Row 2 invalid"], skipped: 1 })
      .mockResolvedValueOnce({ created: 1, errors: ["Row 2 invalid", "Row 3 invalid"], skipped: 0 })
      .mockResolvedValueOnce({ created: 3, errors: ["Row 4 invalid"], skipped: 2 });
    deleteBulkMock.mockResolvedValueOnce({ deleted_count: 1 });

    const user = userEvent.setup();
    renderPanel();
    await screen.findByText("Country");

    const runImport = async () => {
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await user.click(await screen.findByRole("button", { name: "Import CSV" }));
      const dialog = await screen.findByRole("dialog");
      await user.type(within(dialog).getByRole("textbox"), "term,definition\nA,Alpha");
      await user.click(within(dialog).getByRole("button", { name: "Import" }));
    };

    await runImport();
    expect(await screen.findByText("Imported 1 entry.")).toBeInTheDocument();

    await runImport();
    expect(await screen.findByText("Imported 1 entry; 1 row had an error. Skipped 1 existing or repeated term.")).toBeInTheDocument();

    await runImport();
    expect(await screen.findByText("Imported 1 entry; 2 rows had errors.")).toBeInTheDocument();

    await runImport();
    expect(await screen.findByText("Imported 3 entries; 1 row had an error. Skipped 2 existing or repeated terms.")).toBeInTheDocument();

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(await screen.findByRole("button", { name: "Delete all…" }));
    const deleteDialog = await screen.findByRole("dialog");
    await user.click(within(deleteDialog).getByRole("button", { name: "Delete" }));
    expect(await screen.findByText("Deleted 1 entry.")).toBeInTheDocument();
  });

  it("renders localized singular approval and mixed-count CSV import notifications", async () => {
    const deMessages = await loadLocale("de");
    listMock.mockResolvedValue([ENTRY]);
    approveBulkMock.mockResolvedValueOnce({ approved_count: 1 });
    importMock.mockResolvedValueOnce({ created: 1, errors: ["Row 2 invalid", "Row 3 invalid"], skipped: 0 });

    const user = userEvent.setup();
    renderPanel(deMessages);
    await screen.findByText("Country");

    await user.click(screen.getByRole("button", { name: deMessages["glossary.approveAllButton"] }));
    expect(await screen.findByText("1 Eintrag freigegeben.")).toBeInTheDocument();

    await user.click(await screen.findByRole("button", { name: deMessages["glossary.importButton"] }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByRole("textbox"), "term,definition\nA,Alpha");
    await user.click(within(dialog).getByRole("button", { name: deMessages["glossary.importConfirm"] }));

    const result = await screen.findByText("1 Eintrag importiert; 2 Zeilen fehlerhaft.");
    expect(result).toBeInTheDocument();
    expect(result.textContent).not.toContain("{{");
  });

});
