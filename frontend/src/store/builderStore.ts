import { create } from "zustand";
import type { ExecutedPivotQuery, PivotDisplaySettings, Slicer } from "../components/Panels/MeasureQueryPanel/types";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type ObjectType =
  | "source"
  | "join"
  | "dimension"
  | "measure"
  | "aggregate"
  | "target";

// Single source of truth for the drawer-panel id set. Both the deep-link
// allow-list (ModelBuilder) and the drawer title/help maps (Drawer) derive
// from this so they cannot drift out of sync with the PanelId union
// (F-026-09 / F-026-10). Adding a panel here is the only edit needed for a
// new panel to be deep-linkable and titled.
export const PANEL_IDS = [
  "connections",
  "sources",
  "joins",
  "hierarchies",
  "dimensions",
  "conformed-dimensions",
  "fact-groups",
  "measures",
  "aggregates",
  "pockets",
  "personas",
  "row-security",
  "refresh",
  "lineage",
  "diagnostics",
  "endpoints",
  "query",
  "measure-query",
  "glossary",
  "translations",
  "scheduler",
  "settings",
  "predictive",
  "parameters",
  "data-quality",
  "data-tags",
  "impact",
  "impact-analysis",
  "schema-changes",
  "named-sets",
  "saved-queries",
  "scratchpad",
  "model-docs",
  "alerts",
] as const;

export type PanelId = (typeof PANEL_IDS)[number];

// "matrix" is the internal name for what the UI now labels
// "Model Health" — kept as-is to avoid churn across every caller.
// The previously-planned "data" value was removed in Phase G2;
// the store is in-memory only, so no persisted state needs
// clamping.
export type MiniTab = "canvas" | "matrix" | "analytics" | "pivot" | "query" | "kpi-scorecard";

export type ValidationSeverity = "error" | "warning" | "info";

export type RelationNotation = "crowsfoot" | "uml" | "diamond";
export type RelationPathing = "orthogonal" | "straight";

export interface ValidationIssue {
  id: string;
  severity: ValidationSeverity;
  message: string;
  affectedObject?: string;
  affectedType?: ObjectType;
  /** Canvas table the issue points at — enables click-to-navigate. */
  tableId?: string;
  /** Source owning `tableId` (needed by the Sources-panel focus affordance). */
  sourceId?: string;
}

export type MessageSeverity = "info" | "success" | "warning" | "error";

export interface GlobalMessage {
  id: number;
  text: string;
  severity: MessageSeverity;
  at: number;
}

// User-requested notification bell (2026-08-25): the toast Snackbar
// auto-hides after 6s, so a message the user was away for was gone for
// good. History keeps the last N messages so the bell can show them.
const MESSAGE_HISTORY_LIMIT = 30;
let messageIdCounter = 0;

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

export type SearchFocusKind = "dimension" | "measure" | "hierarchy";
export interface SearchFocus {
  kind: SearchFocusKind;
  id: string;
}

export interface CanvasScopeReadout {
  hiddenTables: number;
  excludedFields: number;
}

export interface BuilderWorkingSelection {
  personaId: string | null;
  factGroupId: string | null;
}
export const EMPTY_WORKING_SELECTION: Readonly<BuilderWorkingSelection> = {
  personaId: null, factGroupId: null,
};
export function workingModelKey(projectId: string, modelId: string): string {
  return JSON.stringify([projectId, modelId]);
}

interface BuilderState {
  /** In-memory working choices, independent for each project/model. Not grants. */
  workingSelections: Record<string, BuilderWorkingSelection>;
  workingPrincipal: string | null;
  /** Foreign model IDs admitted per chat. Values stay in workingSelections. */
  chatGroupModels: Record<string, string[]>;
  setChatGroupModels: (context: string, ids: string[]) => void;
  setWorkingSelection: (projectId: string, modelId: string, choice: Partial<BuilderWorkingSelection>) => void;
  setWorkingPrincipal: (principal: string) => void;
  /* Which drawer panel is open (null = closed) */
  activePanel: PanelId | null;

  /* Whether the right-side drawer is expanded to cover the canvas */
  drawerExpanded: boolean;

  /* Currently selected object in sidebar / canvas */
  selectedObjectId: string | null;
  selectedObjectType: ObjectType | null;

  /* Which mini-tab is active */
  miniTab: MiniTab;

  /* Client-side validation issues */
  validationIssues: ValidationIssue[];

  /* Whether the validation tray is expanded (toggled from the status bar) */
  validationExpanded: boolean;

  /* Pending join from canvas drag — pre-populates the join dialog */
  pendingJoin: { leftTableId: string; rightTableId: string } | null;

  /* Canvas → Sources focus: model_table id whose source-list row should be
     expanded, scrolled into view, and briefly highlighted. Cleared by the
     panel after the highlight fires. */
  focusedTableId: string | null;
  focusedSourceId: string | null;

  /* Latest global status message shown in the bottom bar */
  globalMessage: GlobalMessage | null;
  pendingErrors: GlobalMessage[];
  /* A transient message shown beside an error that is still open. */
  globalNotice: GlobalMessage | null;

  /* Rolling history of global messages (newest first), for the notification
     bell — the toast itself auto-hides after 6s. */
  messageHistory: GlobalMessage[];
  unreadMessageCount: number;

  /* Relation layout settings */
  relationNotation: RelationNotation;
  relationPathing: RelationPathing;

  /* Table details drawer — opened by clicking a table node on the canvas
     or a table row in the Sources panel. Canvas renders the drawer. */
  tableDrawerTableId: string | null;

  /* Connection drawing mode — when true, canvas handles are interactive and
     the user can drag between tables to create joins. All other canvas
     interactions (open drawer on click) are suppressed until mode is off. */
  isConnectingMode: boolean;

  /* Which sub-tab of the unified Aggregates panel is active */
  aggregateTab: "list" | "refresh" | "smart-builder" | "predictive" | "settings" | null;

  /* Pivot query panel state — persisted across panel navigation so users
     don't lose results when switching to another panel and back. */
  pivotState: {
    /** Primary measure id (back-compat; mirrors measureSelections[0].measureId). */
    measureId: string;
    /** Ordered measure+agg selections driving the pivot columns. */
    measureSelections: { measureId: string; agg: string }[];
    rowDimIds: string[];
    colDimIds: string[];
    slicers: Slicer[];
    forceLive: boolean;
    executeResult: unknown | null;
    error: string | null;
    /** The query that produced executeResult, retained across panel navigation. */
    executedQuery: ExecutedPivotQuery | null;
    /** Display choices, retained with the answer; absent until the panel opens. */
    display?: PivotDisplaySettings;
  };

  /* Active display locale for i18n translations (null = default English) */
  displayLocale: string | null;

  /* SQL injected from SavedQueriesPanel — consumed once by QueryPanel */
  pendingSql: string | null;

  /* Whether the model builder is in read-only share-link mode. Panels
     should check this to disable editing controls (Bug-5301). */
  readOnly: boolean;

  /* What the canvas persona view hides, published by the Canvas so the
     View as banner can state it (the picker moved from the canvas to the
     header). Null when no scope is active or the canvas is not mounted. */
  canvasScopeReadout: CanvasScopeReadout | null;

  /* Ctrl+K search: the panel object to scroll to and highlight, and the
     canvas table to centre once the Canvas tab has mounted its nodes. Each is
     consumed (cleared) by its owner. */
  searchFocus: SearchFocus | null;
  pendingCenterTableId: string | null;

  /* Immediate (non-debounced) canvas layout flush. Registered by Canvas on
     mount, cleared on unmount. Returns a Promise that resolves when the
     server PATCH completes. Used by the Save dialog's "layout only" mode. */
  flushCanvasLayoutNow: (() => Promise<void>) | null;

  // ---- actions ----
  openPanel: (panel: PanelId) => void;
  activateTool: (panel: PanelId) => void;
  navigateToPanel: (panel: PanelId) => void;
  closePanel: () => void;
  setDrawerExpanded: (expanded: boolean) => void;
  toggleDrawerExpanded: () => void;
  selectObject: (id: string | null, type: ObjectType | null) => void;
  setMiniTab: (tab: MiniTab) => void;
  setValidationIssues: (issues: ValidationIssue[]) => void;
  addValidationIssue: (issue: ValidationIssue) => void;
  clearValidation: () => void;
  setValidationExpanded: (expanded: boolean) => void;
  toggleValidationExpanded: () => void;
  setPendingJoin: (join: { leftTableId: string; rightTableId: string } | null) => void;
  focusTable: (tableId: string, sourceId: string) => void;
  clearFocusedTable: () => void;
  setGlobalMessage: (text: string, severity?: MessageSeverity) => void;
  clearGlobalMessage: () => void;
  clearGlobalNotice: () => void;
  markMessagesRead: () => void;
  clearMessageHistory: () => void;
  setRelationNotation: (notation: RelationNotation) => void;
  setRelationPathing: (pathing: RelationPathing) => void;
  openTableDrawer: (tableId: string) => void;
  closeTableDrawer: () => void;
  setConnectingMode: (active: boolean) => void;
  setAggregateTab: (tab: "list" | "refresh" | "smart-builder" | "predictive" | "settings") => void;
  setPivotState: (state: Partial<BuilderState["pivotState"]>) => void;
  setDisplayLocale: (locale: string | null) => void;
  setPendingSql: (sql: string | null) => void;
  setReadOnly: (readOnly: boolean) => void;
  setFlushCanvasLayoutNow: (fn: (() => Promise<void>) | null) => void;
  setCanvasScopeReadout: (readout: CanvasScopeReadout | null) => void;
  setSearchFocus: (focus: SearchFocus | null) => void;
  setPendingCenterTableId: (tableId: string | null) => void;
  reset: (options?: { preserveWorkingSelections?: boolean }) => void;
}

// ---------------------------------------------------------------------------
// Relation-setting persistence (F-026-18)
//
// Notation and pathing are display preferences (set once in Settings, applied
// to every edge) the modeller expects to survive reopening a model. They
// previously lived only in store memory and were wiped by reset() on every
// model mount, so they silently reverted — inconsistent with the toolbelt
// expansion, which persists. Both persist to localStorage so they survive
// reload and model switches. Relationship end markers are not a preference:
// they are drawn from each join's declared cardinality, which is model data.
// ---------------------------------------------------------------------------

const LS_NOTATION = "tsl.relation.notation";
const LS_PATHING = "tsl.relation.pathing";

function loadRelationNotation(): RelationNotation {
  if (typeof window === "undefined") return "crowsfoot";
  const v = localStorage.getItem(LS_NOTATION);
  return v === "uml" || v === "diamond" || v === "crowsfoot" ? v : "crowsfoot";
}

function loadRelationPathing(): RelationPathing {
  if (typeof window === "undefined") return "orthogonal";
  const v = localStorage.getItem(LS_PATHING);
  return v === "straight" || v === "orthogonal" ? v : "orthogonal";
}

// The active display locale is a user preference persisted to localStorage by
// setDisplayLocale. Like the relation prefs above it must be re-read (not reset
// to English) whenever the store is reset on a model mount — otherwise opening
// any model silently reverts the whole UI to English for non-English users
// (Bug-6374 / F-026-02).
function loadDisplayLocale(): string | null {
  if (typeof window === "undefined") return null;
  return localStorage.getItem("display_locale") || null;
}

function persist(key: string, value: string): void {
  if (typeof window === "undefined") return;
  try {
    localStorage.setItem(key, value);
  } catch {
    // localStorage may be unavailable (private mode / quota) — preferences are
    // non-critical, so swallow rather than break the editor.
  }
}

// ---------------------------------------------------------------------------
// Store
// ---------------------------------------------------------------------------

const initialState = {
  workingSelections: {} as Record<string, BuilderWorkingSelection>,
  workingPrincipal: null as string | null,
  chatGroupModels: {} as Record<string, string[]>,
  activePanel: null as PanelId | null,
  drawerExpanded: false,
  selectedObjectId: null as string | null,
  selectedObjectType: null as ObjectType | null,
  miniTab: "canvas" as MiniTab,
  validationIssues: [] as ValidationIssue[],
  validationExpanded: false,
  pendingJoin: null as { leftTableId: string; rightTableId: string } | null,
  focusedTableId: null as string | null,
  focusedSourceId: null as string | null,
  globalMessage: null as GlobalMessage | null,
  pendingErrors: [] as GlobalMessage[],
  globalNotice: null as GlobalMessage | null,
  messageHistory: [] as GlobalMessage[],
  unreadMessageCount: 0,
  relationNotation: loadRelationNotation(),
  relationPathing: loadRelationPathing(),
  tableDrawerTableId: null as string | null,
  isConnectingMode: false,
  aggregateTab: null as "list" | "refresh" | "smart-builder" | "predictive" | "settings" | null,
  pivotState: {
    measureId: "",
    measureSelections: [] as { measureId: string; agg: string }[],
    rowDimIds: [] as string[],
    colDimIds: [] as string[],
    slicers: [] as Slicer[],
    forceLive: false,
    executeResult: null as unknown | null,
    error: null as string | null,
    executedQuery: null as ExecutedPivotQuery | null,
  },
  displayLocale: loadDisplayLocale() as string | null,
  pendingSql: null as string | null,
  readOnly: false,
  flushCanvasLayoutNow: null as (() => Promise<void>) | null,
  canvasScopeReadout: null as CanvasScopeReadout | null,
  searchFocus: null as SearchFocus | null,
  pendingCenterTableId: null as string | null,
};

export const useBuilderStore = create<BuilderState>()((set, get) => ({
  ...initialState,

  setWorkingSelection: (projectId, modelId, choice) => set((s) => {
    const key = workingModelKey(projectId, modelId);
    const previous = s.workingSelections[key] ?? EMPTY_WORKING_SELECTION;
    const next = { ...previous, ...choice };
    if (previous.personaId === next.personaId && previous.factGroupId === next.factGroupId) return s;
    return {
      workingSelections: { ...s.workingSelections, [key]: next },
      // A previous answer is not an answer under a new working selection.
      pivotState: { ...s.pivotState, executeResult: null, error: null, executedQuery: null },
    };
  }),
  setChatGroupModels: (context, ids) => set((s) => ({
    chatGroupModels: { ...s.chatGroupModels, [context]: ids },
  })),
  setWorkingPrincipal: (principal) => set((s) => s.workingPrincipal === principal ? s : {
    workingPrincipal: principal, workingSelections: {}, chatGroupModels: {},
    pivotState: { ...s.pivotState, executeResult: null, error: null, executedQuery: null },
  }),

  openPanel: (panel) => set({ activePanel: panel }),
  activateTool: (panel) => set((s) => {
    if (panel === "joins") {
      if (s.isConnectingMode) return { isConnectingMode: false, activePanel: null, drawerExpanded: false };
      if (s.readOnly) return s;
      return { isConnectingMode: true, activePanel: "joins" };
    }
    if (s.isConnectingMode) return s;
    return s.activePanel === panel
      ? { activePanel: null, drawerExpanded: false }
      : { activePanel: panel };
  }),
  // User-facing navigation exits join drawing before changing the active panel.
  navigateToPanel: (panel) => set({ activePanel: panel, isConnectingMode: false }),
  closePanel: () => set({ activePanel: null, drawerExpanded: false, isConnectingMode: false }),
  setDrawerExpanded: (expanded) => set({ drawerExpanded: expanded }),
  toggleDrawerExpanded: () => set((s) => ({ drawerExpanded: !s.drawerExpanded })),

  selectObject: (id, type) =>
    set({ selectedObjectId: id, selectedObjectType: type }),

  setMiniTab: (tab) => set({ miniTab: tab }),
  setValidationIssues: (issues) => set({ validationIssues: issues }),
  addValidationIssue: (issue) =>
    set((s) => ({ validationIssues: [...s.validationIssues, issue] })),
  clearValidation: () => set({ validationIssues: [] }),
  setValidationExpanded: (expanded) => set({ validationExpanded: expanded }),
  toggleValidationExpanded: () =>
    set((s) => ({ validationExpanded: !s.validationExpanded })),

  setPendingJoin: (join) => set({ pendingJoin: join }),

  focusTable: (tableId, sourceId) =>
    set({
      activePanel: "sources",
      focusedTableId: tableId,
      focusedSourceId: sourceId,
    }),
  clearFocusedTable: () =>
    set({ focusedTableId: null, focusedSourceId: null }),

  setGlobalMessage: (text, severity = "info") =>
    set((s) => {
      const message: GlobalMessage = {
        id: ++messageIdCounter,
        text,
        severity,
        at: Date.now(),
      };
      // User-requested (2026-08-25): the notification bell's rolling history
      // is for persistent-worthy outcomes (a save/deploy/export/publish
      // succeeded or failed) — not transient "info"-severity UI
      // acknowledgments (e.g. "read-only, action refused", "link copied"),
      // which stay as a toast only and are never worth reviewing later.
      // Confirmation dialogs never reach this store at all (they go through
      // useConfirm(), a separate mechanism), so there is nothing to filter
      // there.
      //
      // An error stays until it is dismissed. Later errors wait behind it;
      // any other message is shown beside it at once, so an open error never
      // hides an outcome or the session-expiry warning.
      const showingError = s.globalMessage?.severity === "error";
      let shown: Partial<BuilderState>;
      if (severity !== "error") {
        shown = showingError ? { globalNotice: message } : { globalMessage: message, globalNotice: null };
      } else if (!showingError) {
        shown = { globalMessage: message, globalNotice: s.globalMessage ?? s.globalNotice };
      } else {
        const known = [s.globalMessage, ...s.pendingErrors].some((error) => error?.text === text);
        shown = known ? {} : { pendingErrors: [...s.pendingErrors, message] };
      }
      if (severity === "info") return shown;
      return {
        ...shown,
        messageHistory: [message, ...s.messageHistory].slice(0, MESSAGE_HISTORY_LIMIT),
        unreadMessageCount: s.unreadMessageCount + 1,
      };
    }),
  clearGlobalMessage: () => set((s) => ({
    globalMessage: s.pendingErrors[0] ?? null,
    pendingErrors: s.pendingErrors.slice(1),
  })),
  clearGlobalNotice: () => set({ globalNotice: null }),
  markMessagesRead: () => set({ unreadMessageCount: 0 }),
  clearMessageHistory: () => set({ messageHistory: [], unreadMessageCount: 0 }),

  setRelationNotation: (notation) => {
    persist(LS_NOTATION, notation);
    set({ relationNotation: notation });
  },
  setRelationPathing: (pathing) => {
    persist(LS_PATHING, pathing);
    set({ relationPathing: pathing });
  },

  openTableDrawer: (tableId) => set({ tableDrawerTableId: tableId }),
  closeTableDrawer: () => set({ tableDrawerTableId: null }),
  setConnectingMode: (active) => set({ isConnectingMode: active }),
  setAggregateTab: (tab) => set({ aggregateTab: tab }),
  setPivotState: (partial) =>
    set((s) => ({ pivotState: { ...s.pivotState, ...partial } })),
  setDisplayLocale: (locale) => {
    if (typeof window !== "undefined") {
      if (locale === null) {
        localStorage.removeItem("display_locale");
      } else {
        localStorage.setItem("display_locale", locale);
      }
    }
    set({ displayLocale: locale });
  },
  setPendingSql: (sql) => set({ pendingSql: sql }),
  setReadOnly: (readOnly) => set({ readOnly }),
  setFlushCanvasLayoutNow: (fn) => set({ flushCanvasLayoutNow: fn }),
  setSearchFocus: (focus) => set({ searchFocus: focus }),
  setPendingCenterTableId: (tableId) => set({ pendingCenterTableId: tableId }),
  setCanvasScopeReadout: (readout) => set((s) => {
    const prev = s.canvasScopeReadout;
    if (prev === readout) return s;
    if (prev && readout && prev.hiddenTables === readout.hiddenTables &&
      prev.excludedFields === readout.excludedFields) return s;
    return { canvasScopeReadout: readout };
  }),

  // reset() runs on every model mount. Relation display preferences and the
  // active display locale (Bug-6374) are persisted to localStorage and must
  // survive the reset — re-read them so a model switch keeps the user's
  // notation/pathing choices and their chosen UI language instead of silently
  // reverting to defaults / English.
  reset: (options) =>
    set({
      ...initialState,
      ...(options?.preserveWorkingSelections ? {
        ...(get().globalMessage?.severity === "error" ? {
          globalMessage: get().globalMessage, pendingErrors: get().pendingErrors,
        } : {}),
        workingSelections: get().workingSelections,
        workingPrincipal: get().workingPrincipal,
        chatGroupModels: get().chatGroupModels,
      } : {}),
      relationNotation: loadRelationNotation(),
      relationPathing: loadRelationPathing(),
      displayLocale: loadDisplayLocale(),
      readOnly: get().readOnly,
    }),
}));
