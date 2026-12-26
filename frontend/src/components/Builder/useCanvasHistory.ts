import { useCallback, useEffect, useRef } from "react";
import { useT } from "../../i18n";
import { modelDraftRestore } from "./modelCacheInvalidation";
import { useHistoryVisit, type HistoryEntry, type HistoryVisit } from "./useHistoryVisit";
import type { Node } from "reactflow";
import type { QueryClient } from "@tanstack/react-query";
import type {
  CalendarAssociationChanges,
  CalendarAssociationRequest,
  CalendarBindRequest,
  CanvasLayout,
  HierarchyCreate,
  HierarchyLevelCreate,
  HierarchyUpdate,
  JoinCreate,
  FieldSurfaceScope,
  GlossaryEntryCreate,
  GlossaryEntryUpdate,
  KpiUpdate,
  KpiHistoryDefinition,
  UserDefinedAttributeCreate,
  UserDefinedAttributeUpdate,
} from "../../api/types";
import {
  dimensionsApi,
  calendarApi,
  hierarchiesApi,
  joinsApi,
  kpisApi,
  measuresApi,
  modelTablesApi,
  namedQueriesApi,
  namedSetsApi,
  parametersApi,
  pocketsApi,
  personasApi,
  rowSecurityApi,
  glossaryApi,
  userDefinedAttributesApi,
} from "../../api/client";
import { invalidateDeployedNamedObjects } from "../../api/hooks";
import { isEditableTarget } from "../../hooks/useGlobalShortcuts";
import { useImpactConfirmedDelete } from "../Confirm";
import type { ImpactAcknowledgement } from "../../api/types_domains/model_impact";
import { ImpactNotConfirmed } from "../../utils/impactAcknowledgement";
import {
  useModelEditorStore,
  beginHistoryApply,
  endHistoryApply,
} from "../../store/useModelEditorStore";

export type NodePositions = Record<string, { x: number; y: number }>;

/** Per-edge layout entries (waypoints, anchor sides/ratios, pathing). */
export type EdgeLayouts = NonNullable<CanvasLayout["edges"]>;
export type TableLayouts = NonNullable<CanvasLayout["tables"]>;

// ---------------------------------------------------------------------------
// Drawer-edit undo/redo (Bug-8227 / G-026-01)
//
// The canvas history originally covered only layout/join/rename actions. A
// modeller editing a measure formula, dimension, hierarchy, persona, KPI or
// named set in a drawer had no way to undo it. To fix this at the root without
// per-panel bespoke logic, every drawer-authored mutation records a generic
// `command` action carrying a forward op and its inverse op. Model-scoped
// entity APIs share the uniform create(p,m,data) / update(p,m,id,data) /
// delete(p,m,id) contract; parent-scoped entities use small adapters below so
// one entity->API registry replays either direction.
// ---------------------------------------------------------------------------

/** Drawer entities whose create/update/delete can be undone/redone. */
export type DrawerEntity =
  | "measure"
  | "dimension"
  | "hierarchy"
  | "persona"
  | "kpi"
  | "namedSet"
  | "namedQuery"
  | "pocket"
  | "rowSecurity"
  | "parameter"
  | "glossary"
  | "userDefinedAttribute"
  | "calendar"
  | "drillThroughSet";

/**
 * A single reversible model-content write. `kind` names the API call to make;
 * `id` targets an existing row (update/delete); `data` carries the create/
 * update payload. A create records the id the server assigns back into the
 * paired delete op (see applyAction) so a later undo/redo can target it.
 */
export interface CommandOp {
  kind: "create" | "update" | "delete";
  id?: string;
  data?: Record<string, unknown>;
}

export interface CalendarAssociationEdit {
  sourceId: string;
  calendarId: string;
  request: CalendarAssociationRequest;
  changes: CalendarAssociationChanges;
}

export type HistoryAction =
  | {
      type: "command";
      entity: DrawerEntity;
      /** Versioned owner returned a new row ID for this previously current row. */
      replacesId?: string;
      /** Applied on redo (re-do the original edit). */
      redo: CommandOp;
      /** Applied on undo (reverse the original edit). */
      undo: CommandOp;
      calendarAssociation?: CalendarAssociationEdit;
    }
  | {
      type: "move";
      /** Positions of ONLY the nodes that changed in this gesture. */
      before: NodePositions;
      after: NodePositions;
      /** Full edge-layout snapshot before/after — populated for layout-preset
       *  redraws so undo restores manual edge routing (waypoints), not just
       *  table positions. Omitted for plain drags, which never touch edges. */
      beforeEdges?: EdgeLayouts;
      afterEdges?: EdgeLayouts;
      /** Full table-layout snapshot before/after — populated for changes that
       *  alter a table's presentation without moving it, notably pinning. The
       *  spec allows extending the move action for exactly this rather than
       *  adding a parallel history type. Omitted for plain drags. */
      beforeTables?: TableLayouts;
      afterTables?: TableLayouts;
    }
  | {
      type: "rename";
      tableId: string;
      sourceId: string;
      oldDisplayName: string;
      newDisplayName: string;
    }
  | {
      type: "addLink";
      joinId: string;
      attributeTargets?: Array<{ kind: "column" | "user_defined_attribute"; id: string }>;
      createData: JoinCreate;
    }
  | {
      type: "deleteLink";
      joinId: string;
      attributeTargets?: Array<{ kind: "column" | "user_defined_attribute"; id: string }>;
      createData: JoinCreate;
    };

export interface CanvasActionEvent {
  action: HistoryAction;
  /** The visit the edit started in (captureHistoryVisit). */
  visit: HistoryVisit;
}

/** Uniform CRUD surface used by command replay; adapters bridge parent scopes. */
interface EntityApi {
  create: (
    p: string,
    m: string,
    data: Record<string, unknown>,
    onReplayFailure?: () => void,
    beforeWrite?: () => void,
  ) => Promise<unknown>;
  update: (p: string, m: string, id: string, data: Record<string, unknown>) => Promise<unknown>;
  delete: (p: string, m: string, id: string, data?: Record<string, unknown>) => Promise<unknown>;
}

function withoutHistoryKeys(
  data: Record<string, unknown>,
  ...keys: string[]
): Record<string, unknown> {
  const payload = { ...data };
  for (const key of keys) delete payload[key];
  return payload;
}

// These four builder entities are scoped by a parent resource in the API. The
// history command still has one stable entity name, while the parent id rides
// in non-wire metadata on the command payload and is stripped before sending.
const userDefinedAttributeEntityApi: EntityApi = {
  create: (p, m, data) => userDefinedAttributesApi.create(
    p,
    m,
    String(data.__table_id),
    withoutHistoryKeys(data, "__table_id") as unknown as UserDefinedAttributeCreate,
  ),
  update: (p, m, id, data) => userDefinedAttributesApi.update(
    p,
    m,
    String(data.__table_id),
    id,
    withoutHistoryKeys(data, "__table_id") as unknown as UserDefinedAttributeUpdate,
  ),
  delete: (p, m, id, data = {}) => userDefinedAttributesApi.delete(
    p,
    m,
    String(data.__table_id),
    id,
  ),
};

const namedSetEntityApi: EntityApi = {
  create: (p, m, data) =>
    typeof data.__recovery_token === "string"
      ? namedSetsApi.restoreDeleted(p, m, data.__recovery_token)
      : namedSetsApi.create(p, m, data as unknown as Parameters<typeof namedSetsApi.create>[2]),
  update: namedSetsApi.update as EntityApi["update"],
  delete: namedSetsApi.deleteForUndo,
};

const pocketEntityApi: EntityApi = {
  create: (p, m, data) => pocketsApi.create(
    p,
    m,
    withoutHistoryKeys(data, "__policy") as unknown as Parameters<typeof pocketsApi.create>[2],
  ),
  update: async (p, m, id, data) => {
    const patch = withoutHistoryKeys(data, "__policy");
    const policy = data.__policy;
    if (policy && typeof policy === "object") {
      return pocketsApi.updateCompound(p, m, id, {
        definition: patch as Parameters<typeof pocketsApi.updateCompound>[3]["definition"],
        policy: policy as { cron_expression?: string | null; is_enabled: boolean },
      });
    }
    return Object.keys(patch).length > 0
      ? pocketsApi.update(p, m, id, patch as unknown as Parameters<typeof pocketsApi.update>[3])
      : {};
  },
  delete: (p, m, id) => pocketsApi.delete(p, m, id),
};

/**
 * Bug-8314: hierarchies are the one drawer entity with child rows. A delete
 * undo re-creates the header through hierarchiesApi.create, but drill levels
 * are separate rows (hierarchiesApi.createLevel) that would be lost. The
 * delete producer snapshots the levels into the `__levels` metadata key of the
 * undo record (HierarchiesPanel deleteHierarchy); this adapter strips the key
 * from the wire payload and replays the level creates in ordinal order after
 * the header create, so undo restores the full hierarchy rather than a header
 * shell. A create-undo (plain delete) cascades levels server-side and needs
 * nothing here.
 */
const hierarchyEntityApi: EntityApi = {
  create: async (p, m, data, onReplayFailure, beforeWrite) => {
    const levels = data.__levels;
    const payload = withoutHistoryKeys(data, "__levels") as unknown as HierarchyCreate;
    beforeWrite?.();
    const created = await hierarchiesApi.create(p, m, payload);
    const newId = (created as { id?: string })?.id;
    if (newId && Array.isArray(levels) && levels.length > 0) {
      const ordered = [...(levels as HierarchyLevelCreate[])].sort(
        (a, b) => (a.ordinal ?? 0) - (b.ordinal ?? 0),
      );
      try {
        for (const level of ordered) {
          beforeWrite?.();
          await hierarchiesApi.createLevel(p, m, newId, level);
        }
      } catch (levelErr) {
        // B1 witness B: the composite replay is not atomic. Compensate by
        // removing the freshly created header (its levels cascade server-side),
        // invalidate the hierarchy query family, and rethrow so the generic
        // catch restores the action and surfaces the failure — no partial
        // hierarchy survives and the stack stays retryable.
        await hierarchiesApi.delete(p, m, newId).catch(() => undefined);
        onReplayFailure?.();
        throw levelErr;
      }
    }
    return created;
  },
  update: (p, m, id, data) =>
    hierarchiesApi.update(p, m, id, data as unknown as HierarchyUpdate),
  delete: (p, m, id) => hierarchiesApi.delete(p, m, id),
};

const calendarEntityApi: EntityApi = {
  create: (p, m, data) => {
    if (typeof data.__recovery_token === "string") {
      return calendarApi.restoreDeleted(p, m, String(data.__source_id), data.__recovery_token);
    }
    const payload = withoutHistoryKeys(data, "__source_id", "__calendar_flow", "__history_provenance");
    // Redo of an auto-create is deliberately metadata-only: the physical
    // table survived the undo and must be rebound, never DROP/recreated.
    if (data.__history_provenance) {
      (payload as Record<string, unknown>).history_provenance = data.__history_provenance;
    }
    return calendarApi.bind(p, m, String(data.__source_id), payload as unknown as CalendarBindRequest);
  },
  update: (p, m, id, data) => calendarApi.update(
    p,
    m,
    String(data.__source_id),
    id,
    withoutHistoryKeys(data, "__source_id"),
  ),
  delete: (p, m, id, data = {}) => data.__calendar_flow === "auto-create" && data.__history_provenance
    ? calendarApi.undoAutoCreate(p, m, String(data.__source_id), id, String(data.__history_provenance))
    : calendarApi.deleteForUndo(p, m, String(data.__source_id), id),
};

const drillThroughSetEntityApi: EntityApi = {
  create: (p, m, data) => measuresApi.updateDrillThroughSet(
    p,
    m,
    String(data.__measure_id),
    withoutHistoryKeys(data, "__measure_id"),
  ),
  update: (p, m, _id, data) => measuresApi.updateDrillThroughSet(
    p,
    m,
    String(data.__measure_id),
    withoutHistoryKeys(data, "__measure_id"),
  ),
  delete: (p, m, _id, data = {}) => measuresApi.resetDrillThroughSet(
    p,
    m,
    String(data.__measure_id),
  ),
};

/**
 * Entity -> API registry for command replay. Each client API is cast to the
 * uniform EntityApi shape. Model-scoped APIs are cast to this surface; the
 * parent-scoped adapters above route their metadata before sending payloads.
 */
/** The entities whose delete the service guards: it may ask the modeller to
 *  confirm what the delete does to other objects, and the confirmed repeat
 *  carries the acknowledgement. */
const GUARDED_DELETE_APIS: Partial<
  Record<DrawerEntity, Pick<typeof measuresApi, "delete">>
> = {
  measure: measuresApi,
  dimension: dimensionsApi,
};

const DRAWER_ENTITY_APIS: Record<DrawerEntity, EntityApi> = {
  measure: measuresApi as unknown as EntityApi,
  dimension: dimensionsApi as unknown as EntityApi,
  hierarchy: hierarchyEntityApi,
  persona: personasApi as unknown as EntityApi,
  kpi: {
    ...kpisApi as unknown as EntityApi,
    update: (p, m, id, data) => kpisApi.update(p, m, id, data as KpiUpdate, "replay"),
  },
  namedSet: namedSetEntityApi,
  namedQuery: namedQueriesApi as unknown as EntityApi,
  pocket: pocketEntityApi,
  rowSecurity: rowSecurityApi as unknown as EntityApi,
  parameter: parametersApi as unknown as EntityApi,
  glossary: glossaryApi as unknown as EntityApi,
  userDefinedAttribute: userDefinedAttributeEntityApi,
  calendar: calendarEntityApi,
  drillThroughSet: drillThroughSetEntityApi,
};

/** Cache-key family each entity's consumers subscribe to, invalidated after a
 *  command replay so canvas/panels refetch. F-026-05: the named-set query cache
 *  is keyed on `namedSets` (camelCase) — both NamedSetsPanel
 *  (NAMED_SETS_QUERY_KEY_PREFIX) and `useNamedSets` subscribe to that. The
 *  earlier `named-sets` value here was the PANEL ID, not the query key, so an
 *  undo/redo of a named-set edit invalidated a family nobody reads and left the
 *  open drawer showing pre-undo rows until a manual refresh. */
export const ENTITY_QUERY_KEYS: Record<DrawerEntity, string[]> = {
  measure: ["measures"],
  dimension: ["dimensions", "modelTables", "allModelTables", "sources"],
  hierarchy: [
    "hierarchies",
    "hierarchy",
    "dimensions",
    "sources",
    "modelTables",
    "allModelTables",
    "joins",
    "hierarchy-health",
  ],
  persona: ["personas"],
  kpi: ["kpis"],
  namedSet: ["namedSets"],
  namedQuery: ["namedQueries"],
  pocket: ["pockets", "pocket-policy", "metrics"],
  rowSecurity: ["row-security"],
  parameter: ["parameters"],
  glossary: ["glossary"],
  userDefinedAttribute: ["userDefinedAttributes", "dimensions", "measures"],
  calendar: ["calendars", "sources", "modelTables", "allModelTables", "joins"],
  // DrillThroughSetEditor reads this dedicated query family. Keep the
  // measure catalogue invalidation too because the set is shown from the
  // measure drawer, but do not leave the dedicated panel stale after replay.
  drillThroughSet: ["drillThroughSet", "measures"],
};

export function positionsFromNodes(nodes: Node[]): NodePositions {
  const positions: NodePositions = {};
  for (const n of nodes) {
    positions[n.id] = { x: n.position.x, y: n.position.y };
  }
  return positions;
}

/** Restrict `before`/`after` to the nodes whose position actually changed. */
function diffPositions(
  before: NodePositions,
  after: NodePositions,
): { before: NodePositions; after: NodePositions } | null {
  const changedBefore: NodePositions = {};
  const changedAfter: NodePositions = {};
  let changed = false;
  for (const id of Object.keys(after)) {
    const b = before[id];
    const a = after[id];
    if (b && (b.x !== a.x || b.y !== a.y)) {
      changedBefore[id] = b;
      changedAfter[id] = a;
      changed = true;
    }
  }
  return changed ? { before: changedBefore, after: changedAfter } : null;
}

/**
 * Canvas undo/redo history.
 *
 * Semantics (F-026-02):
 * - One user gesture = one undo entry. Moves are captured per drag gesture
 *   (`beginMove` at drag start, `endMove` at drag end); renames and join
 *   add/delete arrive as discrete actions via the `canvas-history-action`
 *   window event.
 * - Undo applies the inverse of the most recent action; redo re-applies it.
 * - The history stack itself is session-scoped (cleared on reload / model
 *   change), but the *positions* an undo/redo produces are persisted to the
 *   model's canvas_layout via the `onApplyMove` callback, so an undone move
 *   survives a reload exactly like a normal drag.
 */
export function useCanvasHistory(
  nodes: Node[],
  setNodes: React.Dispatch<React.SetStateAction<Node[]>>,
  projectId: string,
  modelId: string,
  queryClient: QueryClient,
  /** Persist positions applied by undo/redo (write canvas_layout + flush). */
  onApplyMove?: (positions: NodePositions) => void,
  /** Restore an edge-layout snapshot applied by undo/redo of a layout-preset
   *  redraw (rewrite canvas_layout edges + live ReactFlow edge data + flush). */
  onApplyEdges?: (edges: EdgeLayouts) => void,
  /** Restore a table-layout snapshot applied by undo/redo — pins and sizes,
   *  which a position map alone does not carry. */
  onApplyTables?: (tables: TableLayouts) => void,
  /** Surface an undo/redo apply failure to the user (F-026-19). Receives the
   *  caught error so the caller can extract an API message and toast it. */
  onError?: (err: unknown) => void,
  /** F-026-04: when the builder is read-only (viewer role or ?readonly=1) the
   *  history boundary must not replay writes. The keyboard/event listeners are
   *  not bound, undo/redo refuse, and the stacks are cleared on the rising edge
   *  so a leftover author-session stack cannot be replayed after a role flip. */
  readOnly = false,
  beforeContentAction?: (action: HistoryAction, reverse: boolean) => void | (() => void) | Promise<() => void>,
  /** Current optional transport for the existing glossary replay owner. */
  workingScope?: FieldSurfaceScope,
) {
  const glossaryScope = useRef(workingScope);
  glossaryScope.current = workingScope;
  const contentGuard = useRef(beforeContentAction);
  contentGuard.current = beforeContentAction;
  const readOnlyRef = useRef(readOnly);
  readOnlyRef.current = readOnly;
  /** Positions captured at the start of an in-flight drag gesture. */
  const pendingBefore = useRef<NodePositions | null>(null);
  const nodesRef = useRef(nodes);
  nodesRef.current = nodes;
  useEffect(() => { pendingBefore.current = null; }, [projectId, modelId, readOnly]);
  const { undoStack, redoStack, busyRef, visit, canUndo, canRedo,
    syncCan, rebindCommandIds, rebindJoinId, pushAction } = useHistoryVisit(projectId, modelId, readOnly);

  // Query notifications can arrive after a write resolves. Check the cache
  // synchronously too, before touching a restored stack or its clean baseline.
  const generation = modelDraftRestore(queryClient, projectId, modelId)?.generation ?? 0;
  const currentVisit = useCallback((token: HistoryVisit) =>
    token !== null && visit.current === token &&
    (modelDraftRestore(queryClient, projectId, modelId)?.generation ?? 0) === generation,
  [visit, queryClient, projectId, modelId, generation]);

  /**
   * Record a completed move given full before/after position maps.
   *
   * `edgeSnapshots` (optional) carries the full edge-layout state on either
   * side of a layout-preset redraw so undo restores manual edge routing
   * (waypoints/anchors), which the redraw otherwise discards. When supplied,
   * the entry is recorded even if no table position changed (a redraw can
   * leave tables put while rewriting every edge anchor).
   *
   * `tableSnapshots` (optional) does the same for table presentation that is
   * not a position — pinning. Supplying either snapshot is enough to record the
   * entry, because both describe changes a position diff cannot see.
   */
  const recordMove = useCallback(
    (
      before: NodePositions,
      after: NodePositions,
      edgeSnapshots?: { before: EdgeLayouts; after: EdgeLayouts },
      tableSnapshots?: { before: TableLayouts; after: TableLayouts },
    ) => {
      if (!currentVisit(visit.current)) return;
      const diff = diffPositions(before, after);
      if (!diff && !edgeSnapshots && !tableSnapshots) return;
      pushAction({
        type: "move",
        before: diff?.before ?? {},
        after: diff?.after ?? {},
        ...(edgeSnapshots
          ? { beforeEdges: edgeSnapshots.before, afterEdges: edgeSnapshots.after }
          : {}),
        ...(tableSnapshots
          ? { beforeTables: tableSnapshots.before, afterTables: tableSnapshots.after }
          : {}),
      });
    },
    [pushAction, currentVisit, visit],
  );

  /** Call at drag start — captures pre-gesture positions. */
  const beginMove = useCallback(() => {
    pendingBefore.current = positionsFromNodes(nodesRef.current);
  }, []);

  /**
   * Call at drag end. `after` is the authoritative post-gesture position map
   * (the caller owns the layout ref and knows the final positions even when
   * the last render has not committed yet). Falls back to the live nodes.
   */
  const endMove = useCallback(
    (after?: NodePositions) => {
      const before = pendingBefore.current;
      pendingBefore.current = null;
      if (!before) return;
      recordMove(before, after ?? positionsFromNodes(nodesRef.current));
    },
    [recordMove],
  );

  const invalidateEntity = useCallback(
    (entity: DrawerEntity) => {
      for (const key of ENTITY_QUERY_KEYS[entity]) {
        queryClient.invalidateQueries({ queryKey: [key, projectId, modelId] });
      }
      // Measures/dimensions feed the canvas node bodies and the pivot family;
      // hierarchies also feed joins (alias->fact edges). Invalidate the shared
      // canvas-facing families so an undone/redone drawer edit is reflected on
      // the canvas, not just in the owning panel.
      queryClient.invalidateQueries({ queryKey: ["tableAttributes", projectId, modelId] });
    },
    [queryClient, projectId, modelId],
  );

  const invalidateJoins = useCallback(() => {
    queryClient.invalidateQueries({
      queryKey: ["joins", projectId, modelId],
    });
    queryClient.invalidateQueries({
      queryKey: ["tableAttributes", projectId, modelId],
    });
    queryClient.invalidateQueries({
      queryKey: ["dimensions", projectId, modelId],
    });
  }, [queryClient, projectId, modelId]);

  const invalidateTables = useCallback(
    (sourceId: string) => {
      queryClient.invalidateQueries({
        queryKey: ["modelTables", projectId, modelId, sourceId],
      });
      queryClient.invalidateQueries({
        queryKey: ["allModelTables", projectId, modelId],
      });
      queryClient.invalidateQueries({
        queryKey: ["joins", projectId, modelId],
      });
      queryClient.invalidateQueries({
        queryKey: ["dimensions", projectId, modelId],
      });
      queryClient.invalidateQueries({
        queryKey: ["measures", projectId, modelId],
      });
    },
    [queryClient, projectId, modelId],
  );

  const confirmedDelete = useImpactConfirmedDelete();
  const t = useT();

  const applyAction = useCallback(
    async (action: HistoryEntry, reverse: boolean) => {
      const token = visit.current;
      const checkVisit = () => {
        if (!currentVisit(token)) throw new ImpactNotConfirmed();
      };
      checkVisit();
      const verdict = action.type !== "move" ? contentGuard.current?.(action, reverse) : undefined;
      const guard = verdict instanceof Promise ? await verdict : verdict;
      const recheck = () => {
        checkVisit();
        guard?.();
      };
      if (verdict instanceof Promise) recheck();
      // A pending qualification must not suppress unrelated editor writes.
      busyRef.current = "applying";
      beginHistoryApply();
      switch (action.type) {
        case "command": {
          // Replay the inverse op (undo) or the forward op (redo).
          const op = reverse ? action.undo : action.redo;
          const paired = reverse ? action.redo : action.undo;
          const association = action.calendarAssociation;
          if (association) {
            const { sourceId, calendarId, request, changes: before } = association;
            const replay = (options?: ImpactAcknowledgement) => {
              recheck();
              return calendarApi.replayAssociation(projectId, modelId, sourceId, calendarId, {
                association: request,
                dimension: op,
                undo: reverse ? { join_id: before.join_id, created_alias_id: before.created_alias_id } : undefined,
              }, options);
            };
            let result: Awaited<ReturnType<typeof replay>> | undefined;
            if (op.kind === "delete") {
              const deleted = await confirmedDelete(async (options) => { result = await replay(options); });
              if (!deleted) throw new ImpactNotConfirmed();
            } else {
              result = await replay();
            }
            checkVisit();
            if (op.kind === "create" && result?.dimension_id) {
              const staleId = paired.id;
              paired.id = result.dimension_id;
              if (staleId && staleId !== paired.id) rebindCommandIds(action.entity, staleId, paired.id);
            }
            if (!reverse && result) {
              const { changes: after } = result;
              if (before.join_id && after.join_id) {
                rebindJoinId(before.join_id, after.join_id, before.created_alias_id, after.created_alias_id);
              }
              association.changes = after;
              const store = useModelEditorStore.getState();
              if (after.removed_legacy_marker && store.modelId === modelId) store.markDirty();
              if (action.revisionAfter !== undefined) {
                action.revisionBefore = action.revisionAfter - (after.join_id ? 2 : 1);
              }
            }
            invalidateEntity(action.entity);
            invalidateTables(sourceId);
            break;
          }
          const registry: EntityApi = action.entity === "glossary" ? {
            create: (p, m, data) => glossaryApi.create(p, m,
              withoutHistoryKeys(data, "__attachments") as unknown as GlossaryEntryCreate,
              ...(glossaryScope.current ? [glossaryScope.current] : [])),
            update: (p, m, id, data) => glossaryApi.update(p, m, id,
              withoutHistoryKeys(data, "__attachments") as unknown as GlossaryEntryUpdate,
              ...(glossaryScope.current ? [glossaryScope.current] : [])),
            delete: (p, m, id) => glossaryApi.delete(p, m, id,
              ...(glossaryScope.current ? [glossaryScope.current] : [])),
          } : DRAWER_ENTITY_APIS[action.entity];
          if (op.kind === "create") {
            const created = await registry.create(
              projectId,
              modelId,
              op.data ?? {},
              () => invalidateEntity(action.entity),
              ...(action.entity === "hierarchy" ? [() => { recheck(); contentGuard.current?.(action, reverse); }] : []),
            );
            checkVisit();
            const newId = (created as { id?: string })?.id;
            if (action.entity === "kpi" && !newId) throw new Error(t("modelBuilder.undoFailed"));
            // The row was just re-created with a fresh id. The OPPOSITE op is the
            // one that will later act on this row (delete it, or update it), so
            // point it at the live id — mirrors the addLink id-writeback below.
            if (newId) {
              const staleId = paired.id;
              paired.id = newId;
              // Bug-8320: sibling entries for the SAME row still carry the old
              // (now-deleted) id — e.g. an update recorded before the delete.
              // Replaying one of them would 404 and permanently block the rest
              // of the stack (F-026-19 catches it, but the stack stays stuck).
              // Repoint every command op for this entity across both stacks so
              // the whole history targets the live row.
              if (staleId && staleId !== newId) {
                rebindCommandIds(action.entity, staleId, newId, action);
              }
            }
          } else if (op.kind === "update") {
            if (!op.id) throw new Error("update command missing id");
            const updated = await registry.update(projectId, modelId, op.id, op.data ?? {});
            checkVisit();
            if (action.entity === "glossary") {
              const newId = (updated as {id?: string})?.id;
              if (newId && newId !== op.id) {
                const staleId = op.id;
                op.id = newId;
                if (paired.id === staleId) paired.id = newId;
                rebindCommandIds(action.entity, staleId, newId);
              }
            }
          } else {
            if (!op.id) throw new Error("delete command missing id");
            const id = op.id;
            const guarded = GUARDED_DELETE_APIS[action.entity];
            // Without the confirmation the action stays on its stack.
            const deleted = await confirmedDelete(async (options) => {
              // Bug-11142: the scope is checked again after the confirmation.
              recheck();
              if (action.entity === "kpi" && paired.kind === "create") {
                const recovery = (paired.data as KpiHistoryDefinition | undefined)?.composition_recovery;
                const snapshot = await kpisApi.deleteWithHistory(projectId, modelId, id, recovery?.child_ids ?? []);
                // Every deletion captures a new proof for the next atomic restore.
                if (!snapshot || (recovery && !snapshot.composition_recovery))
                  throw new Error(t("modelBuilder.undoFailed"));
                paired.data = op.data = snapshot;
                return snapshot;
              }
              const result = await (options && guarded
                ? guarded.delete(projectId, modelId, id, options)
                : op.data
                  ? registry.delete(projectId, modelId, id, op.data)
                  : registry.delete(projectId, modelId, id));
              if (action.entity === "namedSet" && paired.kind === "create") {
                paired.data = { __recovery_token: (result as { recovery_token: string }).recovery_token };
              }
              if (action.entity === "calendar" && paired.kind === "create") {
                const token = (result as { recovery_token?: string } | undefined)?.recovery_token;
                if (token) paired.data = { ...paired.data, __recovery_token: token };
              }
              return result;
            });
            if (!deleted) throw new ImpactNotConfirmed();
            if (action.entity === "namedQuery") {
              await invalidateDeployedNamedObjects(queryClient, projectId, modelId);
            }
          }
          if (action.entity === "glossary") recheck();
          invalidateEntity(action.entity);
          break;
        }
        case "move": {
          const target = reverse ? action.before : action.after;
          setNodes((ns) =>
            ns.map((n) => {
              const p = target[n.id];
              return p ? { ...n, position: { x: p.x, y: p.y } } : n;
            }),
          );
          // Route the applied positions through the layout-persistence path
          // so an undone/redone move survives a reload (F-026-02).
          onApplyMove?.(target);
          // Restore the edge-layout snapshot for layout-preset redraws so
          // undo brings back manual edge routing, not just table positions
          // (F-026-11 round 2 / review finding 2).
          const targetEdges = reverse ? action.beforeEdges : action.afterEdges;
          if (targetEdges) onApplyEdges?.(targetEdges);
          // Pins (and card sizes) live in the table map, not in the position
          // map, so undoing a pin needs its own restore.
          const targetTables = reverse ? action.beforeTables : action.afterTables;
          if (targetTables) onApplyTables?.(targetTables);
          break;
        }
        case "rename": {
          const name = reverse
            ? action.oldDisplayName
            : action.newDisplayName;
          await modelTablesApi.update(
            projectId,
            modelId,
            action.sourceId,
            action.tableId,
            { display_name: name },
          );
          invalidateTables(action.sourceId);
          break;
        }
        case "addLink": {
          if (reverse) {
            const deleted = await confirmedDelete((options) => {
              recheck();
              return options
                ? joinsApi.delete(projectId, modelId, action.joinId, options)
                : joinsApi.delete(projectId, modelId, action.joinId);
            });
            if (!deleted) throw new ImpactNotConfirmed();
          } else {
            const created = await joinsApi.create(
              projectId,
              modelId,
              action.createData,
            );
            checkVisit();
            rebindJoinId(action.joinId, created.id);
            action.joinId = created.id;
          }
          invalidateJoins();
          break;
        }
        case "deleteLink": {
          if (reverse) {
            const created = await joinsApi.create(
              projectId,
              modelId,
              action.createData,
            );
            checkVisit();
            rebindJoinId(action.joinId, created.id);
            action.joinId = created.id;
          } else {
            const deleted = await confirmedDelete((options) => {
              recheck();
              return options
                ? joinsApi.delete(projectId, modelId, action.joinId, options)
                : joinsApi.delete(projectId, modelId, action.joinId);
            });
            if (!deleted) throw new ImpactNotConfirmed();
          }
          invalidateJoins();
          break;
        }
      }
    },
    [projectId, modelId, queryClient, setNodes, invalidateJoins, invalidateTables, invalidateEntity, onApplyMove, onApplyEdges, onApplyTables, confirmedDelete, t, rebindCommandIds, rebindJoinId, visit, currentVisit, busyRef],
  );

  const finishReplay = useCallback(() => {
    if (busyRef.current === "applying") endHistoryApply();
    busyRef.current = false;
  }, [busyRef]);

  const undo = useCallback(async () => {
    // F-026-04: refuse to replay writes in a read-only session.
    if (readOnlyRef.current || !currentVisit(visit.current)) return;
    if (undoStack.current.length === 0 || busyRef.current) return;
    busyRef.current = "checking";
    const action = undoStack.current.pop()!;
    const startVisit = visit.current;
    // F-026-02: suppress the write interceptor's markDirty for the inverse
    // API call(s) — we reconcile the revision directly below so undoing to the
    // saved baseline clears dirty instead of re-latching it.
    try {
      await applyAction(action, true);
      if (!currentVisit(startVisit)) return; // model changed — discard
      // Undo subtracts this edit's own revision delta from the CURRENT revision
      // (not an absolute jump), so any unrelated out-of-band write that raised
      // the revision after this edit stays counted — the model correctly stays
      // dirty for that write while this specific edit is reconciled away.
      if (action.revisionBefore !== undefined && action.revisionAfter !== undefined) {
        const delta = action.revisionAfter - action.revisionBefore;
        const store = useModelEditorStore.getState();
        store.setRevision(store.currentRevision - delta);
      }
      redoStack.current.push(action);
      syncCan();
    } catch (err) {
      if (!currentVisit(startVisit)) return; // model changed — discard
      // Apply failed (network / 4xx). Restore the action to the undo stack so
      // it is not silently dropped, and surface the failure (F-026-19).
      undoStack.current.push(action);
      syncCan();
      // Not confirming a guarded delete is a choice, not a failure.
      if (!(err instanceof ImpactNotConfirmed)) onError?.(err);
    } finally {
      // Only clear the busy flag if we are still on the same model. The
      // model-change reset already set busyRef to false for the new model;
      // overwriting it here could allow a second in-flight operation to slip
      // through before the first one's finally block runs.
      if (visit.current === startVisit) {
        finishReplay();
      }
    }
  }, [applyAction, syncCan, onError, undoStack, redoStack, busyRef, visit, currentVisit, finishReplay]);

  const redo = useCallback(async () => {
    // F-026-04: refuse to replay writes in a read-only session.
    if (readOnlyRef.current || !currentVisit(visit.current)) return;
    if (redoStack.current.length === 0 || busyRef.current) return;
    busyRef.current = "checking";
    const action = redoStack.current.pop()!;
    const startVisit = visit.current;
    try {
      await applyAction(action, false);
      if (!currentVisit(startVisit)) return; // model changed — discard
      // Redo re-adds this edit's revision delta to the CURRENT revision (the
      // inverse of undo above), preserving any interleaved out-of-band writes.
      if (action.revisionBefore !== undefined && action.revisionAfter !== undefined) {
        const delta = action.revisionAfter - action.revisionBefore;
        const store = useModelEditorStore.getState();
        store.setRevision(store.currentRevision + delta);
      }
      undoStack.current.push(action);
      syncCan();
    } catch (err) {
      if (!currentVisit(startVisit)) return; // model changed — discard
      // Apply failed. Restore the action to the redo stack and surface the
      // failure rather than letting the rejection escape (F-026-19).
      redoStack.current.push(action);
      syncCan();
      // Not confirming a guarded delete is a choice, not a failure.
      if (!(err instanceof ImpactNotConfirmed)) onError?.(err);
    } finally {
      if (visit.current === startVisit) {
        finishReplay();
      }
    }
  }, [applyAction, syncCan, onError, undoStack, redoStack, busyRef, visit, currentVisit, finishReplay]);

  useEffect(() => {
    // F-026-04: do not bind the Ctrl/Cmd+Z/Y shortcut in a read-only session,
    // so a leftover stack cannot be replayed by keyboard after a role flip.
    if (readOnly) return;
    function handleKeyDown(e: KeyboardEvent) {
      if (!(e.ctrlKey || e.metaKey)) return;
      // Bug-7408: reuse the shared editable-target guard so SELECT and
      // contenteditable targets are excluded too — the previous local guard
      // only covered INPUT/TEXTAREA and let Ctrl+Z hijack those controls.
      if (isEditableTarget(e.target)) return;
      if (e.key === "z" && !e.shiftKey) {
        e.preventDefault();
        undo();
      } else if (e.key === "y" || (e.key === "z" && e.shiftKey)) {
        e.preventDefault();
        redo();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [undo, redo, readOnly]);

  return { beginMove, endMove, recordMove, undo, redo, canUndo, canRedo };
}
