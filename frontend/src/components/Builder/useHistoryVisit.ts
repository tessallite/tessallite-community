import { createContext, useContext, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useModelDraftRestore } from "./modelCacheInvalidation";
import { endHistoryApply, useModelEditorStore } from "../../store/useModelEditorStore";
import type { CanvasActionEvent, DrawerEntity, HistoryAction } from "./useCanvasHistory";

/**
 * A stored history entry. `revisionBefore`/`revisionAfter` snapshot the editor
 * store's content revision on either side of the recorded edit so undo/redo can
 * reconcile the dirty flag against the saved baseline (F-026-02):
 *   - undo of an entry restores `currentRevision = revisionBefore`
 *   - redo of an entry restores `currentRevision = revisionAfter`
 * Layout-only moves leave the revision unchanged (before === after), so undoing
 * a move never affects dirty — only content writes do.
 */
export type HistoryEntry = HistoryAction & {
  revisionBefore?: number;
  revisionAfter?: number;
};

const MAX_STACK = 50;

/** The editing visit a history entry belongs to. */
export type HistoryVisit = object | null;

// The visit of the history stack that is open now. An edit captures it when it
// starts and records its entry against it, so an entry whose request outlives
// its visit (another model opened, the same model reopened, the access level
// changed) never enters the next visit's stack.
let openVisit: HistoryVisit = null;

/** Call when an edit starts, before its first request. */
export function captureHistoryVisit(): HistoryVisit {
  return openVisit;
}

// The Builder owns the stack and listens for drawer edits across all tabs.
// Standalone canvases own their own visit when there is no page provider.
function useLocalHistory(projectId: string, modelId: string, readOnly: boolean, parent: boolean, generation: number) {
  const undoStack = useRef<HistoryEntry[]>([]);
  const redoStack = useRef<HistoryEntry[]>([]);
  const busyRef = useRef<false | "checking" | "applying">(false);

  const [canUndo, setCanUndo] = useState(false);
  const [canRedo, setCanRedo] = useState(false);

  // A replay may finish after a tab change, but never reconcile a different
  // visit or an edit session whose permissions have changed.
  const visit = useRef<object | null>(null);
  useLayoutEffect(() => {
    if (parent) return;
    const current = {};
    visit.current = current;
    openVisit = current;
    undoStack.current = [];
    redoStack.current = [];
    busyRef.current = false;
    setCanUndo(false);
    setCanRedo(false);
    return () => {
      if (busyRef.current === "applying") endHistoryApply();
      visit.current = null;
      if (openVisit === current) openVisit = null;
    };
  }, [projectId, modelId, readOnly, parent, generation]);

  const syncCan = useCallback(() => {
    setCanUndo(undoStack.current.length > 0);
    setCanRedo(redoStack.current.length > 0);
  }, []);

  const rebindCommandIds = useCallback((entity: DrawerEntity, oldId: string, newId: string, active?: HistoryEntry) => {
    for (const stack of [undoStack.current, redoStack.current, active ? [active] : []]) {
      for (const entry of stack) {
        if (entry.type !== "command" || entry.entity !== entity) continue;
        for (const op of [entry.redo, entry.undo]) {
          if (op.id === oldId) op.id = newId;
          if (entity === "kpi" && op.data?.parent_kpi_id === oldId)
            op.data = { ...op.data, parent_kpi_id: newId };
        }
      }
    }
  }, []);

  const rebindJoinId = useCallback((oldId: string, newId: string, oldAlias?: string | null, newAlias?: string | null) => {
    for (const stack of [undoStack.current, redoStack.current]) {
      for (const entry of stack) {
        if (entry.type === "addLink" || entry.type === "deleteLink") {
          if (entry.joinId === oldId) entry.joinId = newId;
          if (oldAlias && newAlias) {
            if (entry.createData.left_table_id === oldAlias) entry.createData.left_table_id = newAlias;
            if (entry.createData.right_table_id === oldAlias) entry.createData.right_table_id = newAlias;
          }
        } else if (entry.type === "command" && entry.calendarAssociation?.changes.join_id === oldId) {
          entry.calendarAssociation.changes.join_id = newId;
        } else if (entry.type === "rename" && oldAlias && newAlias && entry.tableId === oldAlias) {
          entry.tableId = newAlias;
        }
      }
    }
  }, []);

  const pushAction = useCallback(
    (action: HistoryAction) => {
      if (action.type === "command" && action.entity === "glossary" && action.replacesId && action.undo.id)
        rebindCommandIds(action.entity, action.replacesId, action.undo.id);
      // F-026-02: snapshot the content revision on either side of this edit.
      // The producing content write (measure/dimension/join/rename PATCH/POST)
      // has already fired and been counted by the interceptor's markDirty, so
      // the store's currentRevision now reflects the post-edit state. A pure
      // layout move records no content write, so before === after and undoing
      // it never toggles dirty.
      const revisionAfter = useModelEditorStore.getState().currentRevision;
      // A dimension command with a new calendar join captures two content
      // writes. Other content actions capture one. Using the delta (not the
      // previous entry's revisionAfter) ensures any interleaved non-history
      // content writes (hierarchy levels, time-variant creates, certify/
      // deprecate, etc.) that raised the revision between two recorded entries
      // stay unreconciled — the model correctly stays dirty for them after
      // undoing the recorded entry. A pure layout move has no content write,
      // so its delta is 0 (before === after).
      const revisionBefore =
        action.type === "move"
          ? revisionAfter // layout-only: no content change
          : revisionAfter - (action.type === "command" && action.calendarAssociation ? 2 : 1);
      const entry: HistoryEntry = { ...action, revisionBefore, revisionAfter };
      undoStack.current.push(entry);
      if (undoStack.current.length > MAX_STACK) undoStack.current.shift();
      redoStack.current = [];
      syncCan();
    },
    [syncCan, rebindCommandIds],
  );

  // Listen for actions dispatched from other components (rename, link add/delete)
  useEffect(() => {
    // F-026-04: a read-only session records no history — external rename/link
    // actions dispatched by other components must not enter the stack.
    if (parent || readOnly) return;
    function handleCanvasAction(e: Event) {
      const detail = (e as CustomEvent<CanvasActionEvent>).detail;
      // Only an edit started in this visit belongs to its stack.
      if (detail?.action && detail.visit !== null && detail.visit === visit.current) {
        pushAction(detail.action);
      }
    }
    window.addEventListener("canvas-history-action", handleCanvasAction);
    return () =>
      window.removeEventListener("canvas-history-action", handleCanvasAction);
  }, [parent, pushAction, readOnly]);

  return { undoStack, redoStack, busyRef, visit, canUndo, canRedo, syncCan, rebindCommandIds, rebindJoinId, pushAction };
}

export const CanvasHistoryContext = createContext<ReturnType<typeof useLocalHistory> | null>(null);

export function useHistoryVisit(projectId: string, modelId: string, readOnly: boolean, generation = 0) {
  const parent = useContext(CanvasHistoryContext);
  const local = useLocalHistory(projectId, modelId, readOnly, !!parent, generation);
  return parent ?? local;
}

// Observe replacements even while another tab owns the screen.
export function useBuilderHistory(projectId: string, modelId: string, readOnly: boolean) {
  const restore = useModelDraftRestore(projectId, modelId);
  return useHistoryVisit(projectId, modelId, readOnly, restore?.generation);
}
