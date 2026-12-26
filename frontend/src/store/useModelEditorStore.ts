import { create } from "zustand";

type ComparisonIssue = "invalid" | "placeholder";

/**
 * Per-model edit state used by:
 *   - the Model Builder toolbar (Save / Deploy buttons disable when not dirty)
 *   - the unsaved-changes guard (beforeunload + react-router blocker)
 *   - the status badge in the Model Builder header
 *
 * A model-scoped write interceptor (see api/client.ts) calls markDirty()
 * after any successful API write to the open model. Save and Revert call
 * markClean() and update the version pointers. Deploy and Undeploy change only
 * the deployed pointer (markDeployed): publishing a saved version leaves the
 * draft, and any edit made while the request ran, as it was.
 *
 * The store is keyed by model ID so navigating between models doesn't
 * leak dirty state from one to the other. setModel() only clears isDirty
 * when the model ID changes; calling it again for the same model (on a
 * background refetch) refreshes the version pointers but keeps isDirty.
 *
 * The draft lives on the server and is shared by every tab and modeller, so
 * the in-session counter alone cannot say whether it holds unsaved edits.
 * reconcileServerChanges() applies the model service's pending-changes answer
 * (on open, after a save and on later refetches); the counter remains for undo
 * reconciliation within the session.
 *
 * draftRevision is the server's draft revision this tab last saw: taken from
 * the model when it opens, then from each write's response. api/client.ts
 * sends it with every write to the open model; a write made from a stale view
 * is refused and sets revisionConflict. editSession changes whenever another
 * model opens (or the editor closes), so a write still queued from the model
 * that was open before keeps that model's revision instead of this one's.
 */
export type ModelEditorState = {
  comparisonIssue: ComparisonIssue | null;
  modelId: string | null;
  isDirty: boolean;
  // Latest saved version_number for the current model (null = no versions yet)
  lastSavedVersion: number | null;
  // Currently deployed version_number, or null when undeployed
  deployedVersion: number | null;
  lastDeployedAt: string | null;
  // F-026-02: monotonic content-revision counter. Every content write bumps
  // `currentRevision`; `savedRevision` records the value at the last save.
  // `isDirty` is derived as `currentRevision !== savedRevision`, so undoing a
  // content edit back to the saved baseline (which sets `currentRevision` back
  // to the pre-edit value via setRevision) clears dirty — a plain "any write
  // happened" latch could not express this. An out-of-band write bumps the
  // revision with no history entry to reconcile it, so it correctly stays dirty.
  currentRevision: number;
  savedRevision: number;
  draftRevision: number | null;
  revisionConflict: boolean;
  editSession: number;
};

/** The toolbar and checklist offer the same ordinary Deploy action. */
export function draftDeployBlock(state: ModelEditorState) {
  if (state.comparisonIssue === "invalid") return "builder.invalidDraftTooltip";
  if (state.comparisonIssue === "placeholder") return "pendingChanges.baseUnavailable";
  return state.isDirty ? "modelBuilder.saveBeforeDeployingTooltip" : null;
}

type Actions = {
  setModel(args: {
    modelId: string;
    lastSavedVersion: number | null;
    deployedVersion: number | null;
    lastDeployedAt: string | null;
    draftRevision?: number | null;
  }): void;
  clearModel(): void;
  markDirty(): void;
  markClean(args?: {
    lastSavedVersion?: number | null;
    deployedVersion?: number | null;
    lastDeployedAt?: string | null;
  }): void;
  /** Record a deploy or undeploy of the open model without touching its
   *  draft. An answer for a model that is no longer open is ignored. */
  markDeployed(modelId: string, args: { deployedVersion: number | null; lastDeployedAt?: string | null }): void;
  /** F-026-02: undo/redo set the revision directly to the value the model had
   *  at that history position, reconciling dirty against the saved baseline
   *  without counting the inverse write as a new forward edit. */
  setRevision(revision: number): void;
  /** Record the draft revision a write made in the open editor session moved
   *  the draft to. A write answered after its session closed is not recorded. */
  adoptDraftRevision(modelId: string, revision: number): void;
  /** A write to the open model was refused because the draft moved elsewhere. */
  markRevisionConflict(modelId: string): void;
  /** Apply the server's pending-changes answer for the open model. */
  reconcileServerChanges(args: {
    modelId: string;
    draftRevision: number | null;
    comparison: "clean" | "changed" | ComparisonIssue;
  }): void;
};

// The newest draft revision each model was loaded at, or reached through a
// write this tab made and saw answered while that write's editor session was
// still open. Such a
// write's own refresh of the data it changed ran in that session, so a reopen
// reloads it, but the model read that carries the revision may come from the
// query cache and predate it; seeding from this keeps the first write after
// reopening from being refused for a change the tab made and loaded itself.
// A write answered after its session closed is never recorded here.
const seenDraftRevisions = new Map<string, number>();

function rememberDraftRevision(modelId: string, revision: number | null | undefined): number | null {
  const seen = seenDraftRevisions.get(modelId);
  if (revision === null || revision === undefined) return seen ?? null;
  const newest = Math.max(seen ?? revision, revision);
  seenDraftRevisions.set(modelId, newest);
  return newest;
}

// savedRevision when the server reports unsaved edits this session did not
// make: no in-session revision equals it, so the model stays dirty until a
// save or a later clean answer, whatever undo does.
const UNSAVED_BEFORE_SESSION = -1;

// F-026-02: while undo/redo is replaying an inverse/forward API write, the
// response interceptor must NOT bump `currentRevision` — the history hook sets
// the revision directly to the reconciled value. The guard lives in a
// dependency-free module (historyApplyGuard.ts) so api/client.ts can import it
// synchronously without pulling in this store module (which would create a
// store -> client -> store import cycle). Re-exported here for callers that
// already depend on the store.
export {
  beginHistoryApply,
  endHistoryApply,
  isApplyingHistory,
} from "./historyApplyGuard";

const initial: ModelEditorState = {
  modelId: null,
  comparisonIssue: null,
  isDirty: false,
  lastSavedVersion: null,
  deployedVersion: null,
  lastDeployedAt: null,
  currentRevision: 0,
  savedRevision: 0,
  draftRevision: null,
  revisionConflict: false,
  editSession: 0,
};

export const useModelEditorStore = create<ModelEditorState & Actions>(
  (set) => ({
    ...initial,
    setModel: ({ modelId, lastSavedVersion, deployedVersion, lastDeployedAt, draftRevision }) =>
      set((state) => {
        const sameModel = state.modelId === modelId;
        // On a genuine model change, reset the revision baseline to clean; a
        // background refetch of the same model preserves the edit revisions so
        // in-session edits (and their dirty state) survive.
        return {
          modelId,
          // Only clear the dirty flag when the open model actually changes
          // (first load or switching models). The Model Builder re-runs this
          // on every model refetch to refresh the version pointers; a
          // background refetch of the *same* model must not wipe edits the
          // user has made since the last save, so preserve isDirty then.
          comparisonIssue: sameModel ? state.comparisonIssue : null,
          isDirty: sameModel ? state.isDirty : false,
          currentRevision: sameModel ? state.currentRevision : 0,
          savedRevision: sameModel ? state.savedRevision : 0,
          // A refetch of the same model must not move the revision: the tab
          // has not reloaded the rest of the model, so a newer value would let
          // a write made from its stale view through.
          draftRevision: sameModel ? state.draftRevision : rememberDraftRevision(modelId, draftRevision),
          revisionConflict: sameModel ? state.revisionConflict : false,
          editSession: sameModel ? state.editSession : state.editSession + 1,
          lastSavedVersion,
          deployedVersion,
          lastDeployedAt,
        };
      }),
    clearModel: () => set((state) => ({ ...initial, editSession: state.editSession + 1 })),
    markDirty: () =>
      set((state) => {
        const currentRevision = state.currentRevision + 1;
        return { currentRevision, isDirty: currentRevision !== state.savedRevision };
      }),
    setRevision: (revision) =>
      set((state) => ({
        currentRevision: revision,
        isDirty: revision !== state.savedRevision,
      })),
    adoptDraftRevision: (modelId, revision) =>
      set((state) =>
        state.modelId !== modelId ? {} : { draftRevision: rememberDraftRevision(modelId, revision) },
      ),
    markRevisionConflict: (modelId) =>
      set((state) => (state.modelId !== modelId ? {} : { revisionConflict: true })),
    reconcileServerChanges: ({ modelId, draftRevision, comparison }) =>
      set((state) => {
        if (state.modelId !== modelId) return {};
        // The answer predates a write this tab has already made.
        if (state.draftRevision !== null && draftRevision !== null && draftRevision < state.draftRevision) {
          return {};
        }
        // An unavailable comparison says nothing about local edits or undo.
        if (comparison === "invalid" || comparison === "placeholder") {
          return { comparisonIssue: comparison };
        }
        if (comparison === "clean") {
          return { comparisonIssue: null, savedRevision: state.currentRevision, isDirty: false };
        }
        // In-session edits already explain the server's unsaved changes; keep
        // the baseline so undoing them back still reads as clean.
        if (state.currentRevision !== state.savedRevision) return { comparisonIssue: null };
        return { comparisonIssue: null, savedRevision: UNSAVED_BEFORE_SESSION, isDirty: true };
      }),
    markDeployed: (modelId, { deployedVersion, lastDeployedAt }) =>
      set((state) => state.modelId !== modelId ? {} : {
        deployedVersion,
        lastDeployedAt: lastDeployedAt !== undefined ? lastDeployedAt : state.lastDeployedAt,
      }),
    markClean: (args) =>
      set((state) => ({
        isDirty: false,
        // The current content is now the saved baseline.
        savedRevision: state.currentRevision,
        lastSavedVersion:
          args?.lastSavedVersion !== undefined
            ? args.lastSavedVersion
            : state.lastSavedVersion,
        deployedVersion:
          args?.deployedVersion !== undefined
            ? args.deployedVersion
            : state.deployedVersion,
        lastDeployedAt:
          args?.lastDeployedAt !== undefined
            ? args.lastDeployedAt
            : state.lastDeployedAt,
      })),
  }),
);

/**
 * Tiny convenience selector — components that just want to know whether
 * to show the "edited" pill don't need the whole store state shape.
 */
export const useIsModelDirty = () =>
  useModelEditorStore((s) => s.isDirty);

/**
 * Pure derivation of the "model is in sync with what queries actually run
 * against" rule, exported separately so it can be unit-tested without a React
 * render and reused by any non-hook caller.
 *
 * The query-router executes every query against the DEPLOYED snapshot, but the
 * builder panels render the current/draft model. The two only agree when the
 * model has NO unsaved edits AND the currently-saved version is the one that is
 * deployed. Anything else (unsaved edits, nothing deployed yet, or a deployment
 * lagging behind the latest save) means the panels show fields that the engine
 * will not honour — so we surface a warning (Bug-5515).
 *
 * Returns `true` when the model needs a save and/or deploy before the panels
 * match the engine, `false` only when it is BOTH saved AND deployed in sync.
 */
export function modelNeedsSaveOrDeploy(state: {
  comparisonIssue?: ComparisonIssue | null;
  isDirty: boolean;
  lastSavedVersion: number | null;
  deployedVersion: number | null;
}): boolean {
  if (state.isDirty || state.comparisonIssue) return true;
  // No deployed snapshot at all, or no saved version to compare against:
  // queries cannot reflect the draft the user is editing.
  if (state.deployedVersion === null || state.lastSavedVersion === null) {
    return true;
  }
  // Saved but the deployment lags behind the latest saved version.
  return state.lastSavedVersion !== state.deployedVersion;
}

/**
 * Single source of truth for the "unsaved or undeployed" warning state shared
 * by the status bar and every query-generating panel (Bug-5515). No panel
 * should re-derive this from raw dirty/version fields — consume this hook so
 * the rule stays in one place.
 */
export const useModelNeedsSaveOrDeploy = () =>
  useModelEditorStore(modelNeedsSaveOrDeploy);

export function hasNewerSavedVersion(saved?: number | null, deployed?: number | null): boolean {
  return saved != null && deployed != null && saved > deployed;
}
