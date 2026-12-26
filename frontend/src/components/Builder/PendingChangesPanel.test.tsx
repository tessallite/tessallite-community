import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { act } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";

import PendingChangesPanel from "./PendingChangesPanel";
import { useModelEditorStore } from "../../store/useModelEditorStore";

// G-013-01 (Bug-9171): the pending-change surface must (1) correctly PARTITION
// unsaved edits from saved-but-undeployed changes, (2) DISCARD-to-saved and
// DISCARD-to-deployed must actually REVERT the editor store state, and (3)
// discards are gated behind confirmation.

const pendingMock = vi.fn();
const discardMock = vi.fn();

vi.mock("../../api/versionsApi", async () => {
  const actual = await vi.importActual<typeof import("../../api/versionsApi")>(
    "../../api/versionsApi",
  );
  return {
    ...actual,
    usePendingChanges: (...args: unknown[]) => pendingMock(...args),
    versionsApi: {
      discardDraft: (...args: unknown[]) => discardMock(...args),
    },
  };
});

const confirmMock = vi.fn().mockResolvedValue(true);
vi.mock("../Confirm", () => ({ useConfirm: () => confirmMock }));

const PROJECT_ID = "proj-1";
const MODEL_ID = "model-1";

/** A measure "added" diff row for one named measure. */
function measureAdded(slug: string) {
  return {
    measures: { added: [{ id: slug, slug }], removed: [], changed: [] },
  };
}

function renderPanel(canModel = true, readNotes?: () => string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function ModelNotes({ read }: { read: () => string }) {
    const model = useQuery({
      queryKey: ["models", PROJECT_ID, MODEL_ID],
      queryFn: () => ({ canvas_layout: { notes: read() } }),
    });
    return <span>{model.data?.canvas_layout.notes}</span>;
  }
  return render(
    <QueryClientProvider client={qc}>
      {readNotes && <ModelNotes read={readNotes} />}
      <PendingChangesPanel
        projectId={PROJECT_ID}
        modelId={MODEL_ID}
        canModel={canModel}
      />
    </QueryClientProvider>,
  );
}

/** Seed the real store: saved v2, deployed v1, with unsaved edits present. */
function seedDirtyStore() {
  act(() => {
    useModelEditorStore.getState().clearModel();
    useModelEditorStore.getState().setModel({
      modelId: MODEL_ID,
      lastSavedVersion: 2,
      deployedVersion: 1,
      lastDeployedAt: "2026-01-01T00:00:00Z",
    });
    useModelEditorStore.getState().markDirty();
  });
}

describe("PendingChangesPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    confirmMock.mockResolvedValue(true);
    discardMock.mockResolvedValue({ status: "ok", restored_to_version: 2 });
    // Default: an unsaved draft measure AND a distinct saved-but-undeployed one.
    pendingMock.mockReturnValue({
      isLoading: false,
      isError: false,
      data: {
        unsaved: {
          base_version: 2,
          base_version_unavailable: false,
          diff: measureAdded("draft_measure"),
        },
        saved_undeployed: {
          deployed_version: 1,
          saved_version: 2,
          diff: measureAdded("saved_measure"),
        },
      },
    });
  });

  it("partitions unsaved edits from saved-but-undeployed changes", async () => {
    seedDirtyStore();
    renderPanel();

    // Both section headers render.
    expect(screen.getByText("Unsaved edits")).toBeInTheDocument();
    expect(screen.getByText("Saved but not deployed")).toBeInTheDocument();
    // Base-version labels are partitioned correctly.
    expect(screen.getByText(/compared to saved v2/i)).toBeInTheDocument();
    expect(screen.getByText(/compared to deployed v1/i)).toBeInTheDocument();

    // Review the unsaved set: it shows the DRAFT measure, not the saved one.
    const reviewButtons = screen.getAllByRole("button", { name: /review changes/i });
    await userEvent.click(reviewButtons[0]);
    expect(await screen.findByText("draft_measure")).toBeInTheDocument();
  });

  it.each([false, true])("discard-to-saved restores the saved draft even when comparison is unavailable (%s)", async (invalid) => {
    pendingMock.mockReturnValue({
      isLoading: false,
      isError: false,
      data: {
        unsaved: {
          base_version: 2,
          base_version_unavailable: false,
          diff: invalid ? null : measureAdded("draft_measure"),
          draft_error: invalid ? "The composite measure is invalid." : null,
        },
        saved_undeployed: { deployed_version: null, saved_version: 2, diff: {} },
      },
    });
    const restoreWarning = "Kept the reporting target because an existing pocket still uses it.";
    seedDirtyStore();
    expect(useModelEditorStore.getState().isDirty).toBe(true);
    let notes = "Draft annotation";
    discardMock.mockImplementationOnce(async () => {
      notes = "Saved annotation";
      return { status: "ok", restored_to_version: 2, restore_warnings: [restoreWarning] };
    });
    renderPanel(true, () => notes);
    expect(await screen.findByText("Draft annotation")).toBeInTheDocument();

    await userEvent.click(
      await screen.findByRole("button", { name: /discard unsaved edits/i }),
    );

    await waitFor(() => expect(discardMock).toHaveBeenCalledTimes(1));
    expect(discardMock).toHaveBeenCalledWith(PROJECT_ID, MODEL_ID, "saved", 2);
    expect(await screen.findByText(restoreWarning)).toBeInTheDocument();
    // Behavioural: the editor state is reverted to the last saved baseline.
    await waitFor(() =>
      expect(useModelEditorStore.getState().isDirty).toBe(false),
    );
    // A draft discard does not move the save/deploy pointers.
    expect(useModelEditorStore.getState().lastSavedVersion).toBe(2);
    expect(useModelEditorStore.getState().deployedVersion).toBe(1);
    expect(await screen.findByText("Saved annotation")).toBeInTheDocument();
  });

  it("discard-to-deployed restores the draft from the deployed version for a modeller", async () => {
    seedDirtyStore();
    let notes = "Draft annotation";
    discardMock.mockImplementationOnce(async () => {
      notes = "Deployed annotation";
      return { status: "ok", restored_to_version: 1 };
    });
    renderPanel(true, () => notes);
    expect(await screen.findByText("Draft annotation")).toBeInTheDocument();

    // A deployed model refuses a discard to the latest saved version, so only
    // the deployed-version discard is offered.
    expect(
      screen.queryByRole("button", { name: /discard unsaved edits/i }),
    ).not.toBeInTheDocument();
    await userEvent.click(
      await screen.findByRole("button", { name: /discard to deployed version/i }),
    );

    await waitFor(() => expect(discardMock).toHaveBeenCalledTimes(1));
    expect(discardMock).toHaveBeenCalledWith(PROJECT_ID, MODEL_ID, "deployed", 1);
    await waitFor(() =>
      expect(useModelEditorStore.getState().isDirty).toBe(false),
    );
    // A draft discard moves neither the save nor the deploy pointer.
    expect(useModelEditorStore.getState().lastSavedVersion).toBe(2);
    expect(useModelEditorStore.getState().deployedVersion).toBe(1);
    expect(screen.getByText("Deployed annotation")).toBeInTheDocument();
  });

  it("does not discard when the confirmation is dismissed", async () => {
    confirmMock.mockResolvedValue(false);
    seedDirtyStore();
    renderPanel();

    await userEvent.click(
      await screen.findByRole("button", { name: /discard to deployed version/i }),
    );
    await waitFor(() => expect(confirmMock).toHaveBeenCalledTimes(1));
    expect(discardMock).not.toHaveBeenCalled();
    // Store stays dirty because nothing was discarded.
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });

  // Bug-9387: "Discard unsaved edits" POSTs /discard-draft, which the backend
  // gates on require_role("modeler"). The button previously rendered for a
  // caller who cannot author the model (viewer / read-only share link) and
  // 403s on click. It must be hidden behind the same authoring capability that
  // gates Save, with a hint instead of a dead actionable button.
  it("hides both discards for a caller who cannot author the model (Bug-9387)", async () => {
    seedDirtyStore();
    renderPanel(false);

    await screen.findByText("Unsaved edits");
    expect(
      screen.queryByRole("button", { name: /discard unsaved edits/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /discard to deployed version/i }),
    ).not.toBeInTheDocument();
    // The read-only hint explains the withdrawn action.
    expect(
      screen.getByText("This model is open read-only, so pending edits cannot be discarded."),
    ).toBeInTheDocument();
    // Reviewing changes remains available to a viewer.
    expect(
      screen.getAllByRole("button", { name: /review changes/i }).length,
    ).toBeGreaterThanOrEqual(1);
    // A viewer can never author unsaved edits, so the mutation stays untouched.
    expect(discardMock).not.toHaveBeenCalled();
  });

  it.each([
    { canModel: true, savedChange: true },
    { canModel: true, savedChange: false },
    { canModel: false, savedChange: true },
  ])("keeps saved review and authorised recovery with an invalid draft ($canModel, $savedChange)", async ({
    canModel, savedChange,
  }) => {
    const detail = "The composite measure 'Margin' shares its definition with another measure.";
    pendingMock.mockReturnValue({
      isLoading: false,
      isError: false,
      data: {
        unsaved: { base_version: 2, base_version_unavailable: false, diff: null, draft_error: detail },
        saved_undeployed: {
          deployed_version: 1,
          saved_version: 2,
          diff: savedChange ? measureAdded("saved_measure") : {},
        },
      },
    });
    renderPanel(canModel);

    expect(screen.getByRole("alert")).toHaveTextContent(detail);
    expect(screen.queryByText(/no pending changes/i)).not.toBeInTheDocument();
    if (savedChange) {
      await userEvent.click(screen.getByRole("button", { name: /review changes/i }));
      expect(await screen.findByText("saved_measure")).toBeInTheDocument();
    }
    const discard = screen.queryByRole("button", { name: /discard to deployed version/i });
    if (canModel) {
      expect(discard).toBeEnabled();
      await userEvent.click(discard!);
      await waitFor(() => expect(discardMock).toHaveBeenCalledWith(PROJECT_ID, MODEL_ID, "deployed", 1));
    } else {
      expect(discard).not.toBeInTheDocument();
      expect(discardMock).not.toHaveBeenCalled();
    }
  });

  it("shows a 'no pending changes' message when everything is in sync", async () => {
    pendingMock.mockReturnValue({
      isLoading: false,
      isError: false,
      data: {
        unsaved: {
          base_version: 2,
          base_version_unavailable: false,
          diff: {},
        },
        saved_undeployed: { deployed_version: 2, saved_version: 2, diff: {} },
      },
    });
    seedDirtyStore();
    renderPanel();
    expect(screen.getByText(/no pending changes/i)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /discard unsaved edits/i }),
    ).not.toBeInTheDocument();
  });
});
