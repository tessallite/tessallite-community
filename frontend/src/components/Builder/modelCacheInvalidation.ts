import { skipToken, useQuery, type QueryClient } from "@tanstack/react-query";
import { useModelEditorStore } from "../../store/useModelEditorStore";

/**
 * The full set of model-scoped React Query keys that a hard rewrite of live
 * model state (revert, or a draft discard — G-013-01) must invalidate so every
 * builder panel re-fetches the restored definition instead of showing stale
 * pre-rewrite data.
 *
 * This is the single source of truth for that list: both the Versions dialog
 * revert handler and the pending-change discard actions call
 * {@link invalidateModelScopedCaches} so the two paths can never drift (a
 * revert that refreshed a cache a discard forgot would leave a stale panel).
 * Each key is invalidated as ``[key, projectId, modelId]``; keys stored under a
 * longer suffix (e.g. translations keyed by locale) are matched by prefix.
 */
export const MODEL_SCOPED_CACHE_KEYS: readonly string[] = [
  "versions",
  "models",
  "sources",
  "dimensions",
  "default-date-dimensions",
  "unassigned-dates-intel",
  "calendarCoverage",
  "measures",
  "joins",
  "hierarchies",
  "hierarchiesWithLevels",
  "hierarchy",
  "hierarchyLevels",
  "aggregates",
  "allModelTables",
  "modelTablesWithAttributes",
  "modelTables",
  "tableAttributes",
  "userDefinedAttributes",
  "personas",
  "pockets",
  "glossary",
  // Bug-5656: snapshot-restored governance categories.
  "row-security",
  "data-tags",
  "namedSets",
  "namedQueries",
  "kpis",
  "parameters",
  "data-quality-rules",
  "targets",
  "lineage",
  "aiSchedulerConfig",
  "scratchpad-measures",
  "savedQueries",
  "version-diff",
  // Bug-7152: schema-v3 caches under independent keys (translations keyed by
  // [.., modelId, locale] — the [.., modelId] prefix clears every locale).
  "alias-map",
  "model-settings",
  "translations",
  // G-013-01: the pending-change surface itself must recompute after a rewrite.
  "pending-changes",
  "alerts",
  // Bug-10507: fact groups, their assistant and conformed dimensions are part
  // of the restored definition too.
  "factGroups",
  "factGroupAssistant",
  "conformedDimensions",
];

export function invalidateModelScopedCaches(
  qc: QueryClient,
  projectId: string,
  modelId: string,
): Promise<unknown> {
  return Promise.all(MODEL_SCOPED_CACHE_KEYS.map((key) =>
    qc.invalidateQueries({ queryKey: [key, projectId, modelId] }),
  ));
}

type DraftRestore = {
  generation: number;
  phase: "writing" | "refreshing" | "idle";
};

function draftRestoreKey(projectId: string, modelId: string) {
  return ["model-draft-restore", projectId, modelId];
}

export function modelDraftRestore(qc: QueryClient, projectId: string, modelId: string) {
  return qc.getQueryData<DraftRestore>(draftRestoreKey(projectId, modelId));
}

export function useModelDraftRestore(projectId: string, modelId: string) {
  return useQuery<DraftRestore>({
    queryKey: draftRestoreKey(projectId, modelId),
    queryFn: skipToken,
  }).data;
}

/** Revert and both discard actions replace the draft in the open editor.
 * Fence old canvas work as soon as the rewrite starts. Once it succeeds, keep
 * the canvas closed until model reads started after that write have settled. */
export async function restoreModelDraft<T>(
  qc: QueryClient,
  projectId: string,
  modelId: string,
  rewrite: () => Promise<T>,
): Promise<T> {
  const editorSession = useModelEditorStore.getState().editSession;
  const key = draftRestoreKey(projectId, modelId);
  const previous = modelDraftRestore(qc, projectId, modelId);
  if (previous && previous.phase !== "idle") throw new Error();
  const generation = previous?.generation ?? 0;
  qc.setQueryData<DraftRestore>(key, { generation, phase: "writing" });
  let result: T;
  try {
    result = await rewrite();
  } catch (error) {
    qc.setQueryData<DraftRestore>(key, { generation, phase: "idle" });
    throw error;
  }

  qc.setQueryData<DraftRestore>(key, { generation: generation + 1, phase: "refreshing" });
  const editor = useModelEditorStore.getState();
  if (editor.editSession === editorSession && editor.modelId === modelId) editor.markClean();
  try {
    // Cancel pre-rewrite reads, including a cached or in-flight table batch
    // shared by the individual cards and the canvas catalogue.
    await Promise.all(MODEL_SCOPED_CACHE_KEYS.map((cacheKey) =>
      qc.cancelQueries({ queryKey: [cacheKey, projectId, modelId] }),
    ));
    const refresh = invalidateModelScopedCaches(qc, projectId, modelId);
    // React Query's invalidation promise skips paused reads. If connectivity
    // went away after the rewrite, keep the canvas closed until these reads
    // resume and finish. Fetch joins the existing request for each query.
    const pausedCanvasReads = ["models", "sources", "allModelTables", "joins"].flatMap((cacheKey) =>
      qc.getQueryCache().findAll({
        queryKey: [cacheKey, projectId, modelId], type: "active", fetchStatus: "paused",
      }),
    );
    await Promise.allSettled([refresh, ...pausedCanvasReads.map((query) => query.fetch())]);
  } finally {
    qc.setQueryData<DraftRestore>(key, { generation: generation + 1, phase: "idle" });
  }
  return result;
}
