// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConfirmProvider } from "../Confirm";
import { ModelToolbarActions } from "./header/ModelToolbarActions";
import { I18nContext, getMessages } from "../../i18n";
import { useModelEditorStore } from "../../store/useModelEditorStore";

const pendingMock = vi.fn();
vi.mock("../../api/versionsApi", async (original) => ({
  ...(await original<typeof import("../../api/versionsApi")>()),
  usePendingChanges: () => pendingMock(),
}));

import ServerDraftSync from "./ServerDraftSync";

const en = getMessages("en");
const renderSync = (modelId: string) =>
  render(
    <I18nContext.Provider value={en}>
      <ServerDraftSync projectId="p1" modelId={modelId} canReadDraft />
    </I18nContext.Provider>,
  );
const answer = (changed: number, baseUnavailable = false, draftRevision = 5) => ({
  data: {
    unsaved: {
      base_version: 3,
      base_version_unavailable: baseUnavailable,
      diff: { measures: { added: [], removed: [], changed: Array(changed).fill({}) } },
    },
    saved_undeployed: { deployed_version: 3, saved_version: 3, diff: {} },
    draft_revision: draftRevision,
  },
});
const open = (modelId: string) =>
  act(() =>
    useModelEditorStore.getState().setModel({
      modelId, lastSavedVersion: 3, deployedVersion: 3, lastDeployedAt: null, draftRevision: 5,
    }),
  );

describe("ServerDraftSync", () => {
  beforeEach(() => {
    pendingMock.mockReset();
    act(() => useModelEditorStore.getState().clearModel());
  });

  it("shows the draft as unsaved when the server holds edits no saved version has", () => {
    open("edited-elsewhere");
    pendingMock.mockReturnValue(answer(2));
    renderSync("edited-elsewhere");
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });

  it.each([true, false])("reports an invalid persisted draft until repair (deployed %s)", (deployed) => {
    const modelId = deployed ? "invalid-deployed" : "invalid-undeployed";
    const deployedVersion = deployed ? 3 : null;
    act(() => useModelEditorStore.getState().setModel({
      modelId, lastSavedVersion: 3, deployedVersion, lastDeployedAt: null, draftRevision: 5,
    }));
    const pending = answer(0).data;
    const saved = { ...pending.saved_undeployed, deployed_version: deployedVersion };
    const invalid = {
      ...pending, saved_undeployed: saved,
      unsaved: { ...pending.unsaved, diff: null, draft_error: "Invalid composite measure" },
    };
    pendingMock.mockReturnValue({ data: invalid });
    const client = new QueryClient();
    const editor = () => (
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <I18nContext.Provider value={en}>
            <ConfirmProvider>
              <ServerDraftSync projectId="p1" modelId={modelId} canReadDraft />
              <ModelToolbarActions projectId="p1" projectSlug="project" modelId={modelId} isDeployed={deployed} />
            </ConfirmProvider>
          </I18nContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const view = render(editor());
    expect(useModelEditorStore.getState()).toMatchObject({ comparisonIssue: "invalid", isDirty: false });
    expect(screen.getByTestId("model-status-chip")).toHaveTextContent(/invalid draft/i);
    if (deployed) expect(screen.getByTestId("btn-undeploy")).toBeEnabled();
    else expect(screen.getByTestId("btn-deploy")).toBeDisabled();

    act(() => useModelEditorStore.getState().adoptDraftRevision(modelId, 6));
    pendingMock.mockReturnValue({ data: { ...answer(0, false, 6).data, saved_undeployed: saved } });
    view.rerender(editor());
    expect(screen.getByTestId("model-status-chip")).toHaveTextContent(deployed ? /deployed v3/i : /saved v3/i);
    pendingMock.mockReturnValue({ data: invalid });
    view.rerender(editor());
    expect(useModelEditorStore.getState().comparisonIssue).toBeNull();
    if (!deployed) expect(screen.getByTestId("btn-deploy")).toBeEnabled();
  });

  it.each(["placeholder", "invalid draft"])("keeps unsaved edits marked when the comparison is unavailable (%s)", (reason) => {
    open("placeholder-base");
    act(() => useModelEditorStore.getState().markDirty());
    const pending = answer(0, reason === "placeholder");
    if (reason === "invalid draft") {
      pendingMock.mockReturnValue({
        data: {
          ...pending.data,
          unsaved: { ...pending.data.unsaved, diff: null, draft_error: "The draft is invalid." },
        },
      });
    } else {
      pendingMock.mockReturnValue(pending);
    }
    renderSync("placeholder-base");
    expect(useModelEditorStore.getState().comparisonIssue).toBe(reason === "placeholder" ? "placeholder" : "invalid");
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });

  it("offers a reload after a write is refused and clears the editor so leaving needs no prompt", () => {
    open("refused-write");
    pendingMock.mockReturnValue(answer(2));
    renderSync("refused-write");
    expect(screen.queryByRole("alertdialog")).toBeNull();

    act(() => useModelEditorStore.getState().markRevisionConflict("refused-write"));
    fireEvent.click(screen.getByRole("button", { name: en["modelBuilder.draftConflictReload"] }));
    expect(useModelEditorStore.getState()).toMatchObject({ modelId: null, isDirty: false });
  });

  it("tells the modeller when the server draft has moved past this tab, until this tab catches up", () => {
    open("changed-elsewhere");
    pendingMock.mockReturnValue(answer(0, false, 5));
    const view = renderSync("changed-elsewhere");
    expect(screen.queryByText(en["modelBuilder.draftChangedElsewhere"])).toBeNull();

    pendingMock.mockReturnValue(answer(1, false, 6));
    view.rerender(
      <I18nContext.Provider value={en}>
        <ServerDraftSync projectId="p1" modelId="changed-elsewhere" canReadDraft />
      </I18nContext.Provider>,
    );
    expect(screen.getByText(en["modelBuilder.draftChangedElsewhere"])).toBeTruthy();

    // The answer was read while this tab's own write was in flight.
    act(() => useModelEditorStore.getState().adoptDraftRevision("changed-elsewhere", 6));
    expect(screen.queryByText(en["modelBuilder.draftChangedElsewhere"])).toBeNull();
  });

  it("keeps a dismissed notice closed until the draft moves again", () => {
    open("dismissed");
    pendingMock.mockReturnValue(answer(1, false, 6));
    const view = renderSync("dismissed");
    fireEvent.click(screen.getByRole("button", { name: en["common.close"] }));
    expect(screen.queryByText(en["modelBuilder.draftChangedElsewhere"])).toBeNull();

    pendingMock.mockReturnValue(answer(2, false, 7));
    view.rerender(
      <I18nContext.Provider value={en}>
        <ServerDraftSync projectId="p1" modelId="dismissed" canReadDraft />
      </I18nContext.Provider>,
    );
    expect(screen.getByText(en["modelBuilder.draftChangedElsewhere"])).toBeTruthy();
  });
});
