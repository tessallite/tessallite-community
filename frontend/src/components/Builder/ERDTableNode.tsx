/**
 * ERDTableNode — custom ReactFlow node that renders a table box in ERD style.
 * Shows table name, type badge, and a scrollable attribute list.
 */
import { memo, useEffect, useRef, useState } from "react";
import { useT } from "../../i18n";
import {
  Handle,
  NodeResizer,
  Position,
  useStore,
} from "reactflow";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import EditIcon from "@mui/icons-material/Edit";
import TableRowsIcon from "@mui/icons-material/TableRows";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import BoltIcon from "@mui/icons-material/Bolt";
import ViewCompactIcon from "@mui/icons-material/ViewCompact";
import { modelTablesApi } from "../../api/client";
import { extractApiError } from "../../utils/extractApiError";
import { canPerform } from "../../auth/explorerPrivileges";
import { useCanvasTableAttributes, useSources, useTargetAvailability } from "../../api/hooks";
import type { ModelTable, TableAttribute } from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import { font, nodeHeader, nodeHeaderFallback, palette } from "../../theme/tokens";
import TableEditDialog from "../Panels/TableEditDialog";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import { MIN_TABLE_HEIGHT, MIN_TABLE_WIDTH } from "./layout/tablePresentation";
import { tableTypeBadge } from "./tableTypeLabels";
import canvasView from "./canvasView.config.json";
import { segmentOf, type SegmentKey, type SegmentationRefs } from "./factSegmentation";

/**
 * One colour for "locked", used by a position-locked card and by a locked
 * relationship alike, so the canvas says the same thing the same way. Chosen to
 * sit apart from the selection gold and from every table-type header colour.
 */
const LOCKED_ACCENT = "#C2185B";
const LOCKED_ACCENT_SOFT = "rgba(194,24,91,0.28)";

/**
 * One hierarchy-on-this-table descriptor used by A3 (hierarchy grouping
 * overlay on dim nodes).  One entry per hierarchy that contributes any
 * level whose key attribute lives on this table.
 */
export interface HierarchyGroupOnTable {
  id?: string;
  name: string;
  levels: Array<{ id?: string; name: string; ordinal: number; column_name: string }>;
}

/**
 * Counts for the aggregate + pocket overlay (A6).  Only populated for fact
 * tables.  Chips are hidden on the node when both counts are zero so the
 * header stays clean on new models.
 */
export interface OverlayCounts {
  aggregates: number;
  pockets: number;
}

export interface ERDNodeData {
  table: ModelTable;
  projectId: string;
  modelId: string;
  segmentation?: SegmentationRefs;
  hierarchyGroups?: HierarchyGroupOnTable[];
  overlay?: OverlayCounts;
  /**
   * The current binding owner's table verdict. Unavailable tables render
   * gray; partial-table attribute verdicts remain individually visible.
   */
  dimmed?: boolean;
  /**
   * Read-only canvas (a `?readonly=1` share link). When true the table-edit
   * affordances (rename / classify / open editor via header click) are hidden
   * so the view honours its "read only" promise (F-026-16). Server RBAC is the
   * real control; this stops the UI contradicting itself.
   */
  readOnly?: boolean;
  /**
   * A locked relationship docks to this card, so its position and size are
   * frozen (R06). Resizing is withdrawn here; the move refusal lives in the
   * canvas' change handler, where it can also explain itself.
   */
  lockedByRoute?: boolean;
  /**
   * This card is an endpoint of the currently selected relationship (R09).
   * Selecting a join has to light up the whole relationship — the connector and
   * both tables it connects — or the user has to trace the line by eye to see
   * what it actually joins.
   */
  joinHighlighted?: boolean;
  /**
   * Held in place against automatic arrangement (R06). Shown on the card so a
   * user can see why Arrange left this table where it was, without opening the
   * layout panel.
   */
  pinned?: boolean;
}

const SEGMENT_ORDER: Array<{ key: SegmentKey; label: string }> = [
  { key: "measures", label: "erdSegment.measures" },
  { key: "dimensions", label: "erdSegment.dimensions" },
  { key: "keys", label: "erdSegment.dimensionKeys" },
  { key: "levels", label: "erdSegment.levels" },
  { key: "unused", label: "erdSegment.unused" },
];

function sectionStorageKey(tableId: string): string {
  return `tsl.nodeSect.${tableId}`;
}

function loadSectionState(tableId: string): Record<SegmentKey, boolean> {
  const defaults: Record<SegmentKey, boolean> = {
    measures: true,
    dimensions: true,
    keys: true,
    levels: true,
    unused: true,
  };
  if (typeof window === "undefined") return defaults;
  try {
    const raw = window.sessionStorage.getItem(sectionStorageKey(tableId));
    if (!raw) return defaults;
    const parsed = JSON.parse(raw) as Partial<Record<SegmentKey, boolean>>;
    return {
      measures: parsed.measures ?? true,
      dimensions: parsed.dimensions ?? true,
      keys: parsed.keys ?? true,
      levels: parsed.levels ?? true,
      unused: parsed.unused ?? true,
    };
  } catch {
    return defaults;
  }
}

function saveSectionState(tableId: string, state: Record<SegmentKey, boolean>) {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(sectionStorageKey(tableId), JSON.stringify(state));
  } catch {
    // sessionStorage full or disabled — silently ignore.
  }
}

function typeInfo(dt: string): { label: string; color: string } {
  const t = dt.toLowerCase();
  if (/\bint|bigint|smallint|serial/.test(t)) return { label: "int", color: "#3A5EA8" };
  if (/float|double|decimal|numeric|real|money/.test(t)) return { label: "num", color: "#006C35" };
  if (/timestamp|datetime/.test(t)) return { label: "ts", color: "#A67C00" };
  if (/\bdate\b/.test(t)) return { label: "dt", color: "#A67C00" };
  if (/bool/.test(t)) return { label: "bool", color: "#6B4C8A" };
  if (/char|text|varchar|string|name/.test(t)) return { label: "str", color: "#5A6577" };
  if (/uuid/.test(t)) return { label: "uuid", color: "#5A6577" };
  if (/json|array/.test(t)) return { label: "json", color: "#6B4C3A" };
  const fallback = t.replace(/[^a-z0-9]/g, "").slice(0, 4);
  return { label: fallback || "col", color: "#5A6577" };
}

// Header styles come from central tokens — no hardcoded colours here.
const FALLBACK_HEADER = nodeHeaderFallback;

// Tiny 1 px centre-point handles — always mounted so ReactFlow can render
// edges between nodes.  A line takes its docks from the two card rectangles,
// so a column row has no handle of its own: thousands of them made a large
// model slow to open.  They are invisible and never intercept pointer events,
// so they never block the attribute scrollbar.
const GHOST_HANDLE: React.CSSProperties = {
  background: "transparent",
  border: "none",
  borderRadius: 0,
  width: 1,
  height: 1,
  minWidth: 1,
  minHeight: 1,
  pointerEvents: "none",
};

// Full-perimeter overlay handles — always mounted so ReactFlow's handle
// registry stays stable.  Interactivity is toggled via CSS pointerEvents only;
// mounting/unmounting handles mid-session causes ReactFlow to lose the drag
// state and the connection line stops rendering.
function PerimeterHandles({ connecting }: { connecting: boolean }) {
  const pe = connecting ? "auto" : "none";
  const cur = connecting ? "crosshair" : "default";
  const overlay: React.CSSProperties = {
    background: "transparent",
    border: "none",
    borderRadius: 0,
    zIndex: 10,
    pointerEvents: pe,
    cursor: cur,
  };
  return (
    <>
      {/* Ghost handles — always present for edge rendering */}
      <Handle type="source" id="left"   position={Position.Left}   style={GHOST_HANDLE} />
      <Handle type="source" id="right"  position={Position.Right}  style={GHOST_HANDLE} />
      <Handle type="source" id="top"    position={Position.Top}    style={GHOST_HANDLE} />
      <Handle type="source" id="bottom" position={Position.Bottom} style={GHOST_HANDLE} />

      {/* Full-perimeter interactive overlay — always mounted, pointer events
          toggled via CSS so the drag gesture never loses its start point. */}
      <Handle type="source" id="left-i"   position={Position.Left}
        style={{ ...overlay, width: 14, height: "100%", top: 0, left: 0, transform: "none" }} />
      <Handle type="source" id="right-i"  position={Position.Right}
        style={{ ...overlay, width: 14, height: "100%", top: 0, right: 0, left: "auto", transform: "none" }} />
      <Handle type="source" id="top-i"    position={Position.Top}
        style={{ ...overlay, height: 14, width: "100%", left: 0, top: 0, transform: "none" }} />
      <Handle type="source" id="bottom-i" position={Position.Bottom}
        style={{ ...overlay, height: 14, width: "100%", left: 0, bottom: 0, top: "auto", transform: "none" }} />
    </>
  );
}

// ---------------------------------------------------------------------------
// Row and section renderers for the column list.  Extracted so the segmented
// (fact) and flat (dim) layouts share the same leaf row presentation.
// ---------------------------------------------------------------------------
type TargetDisplay = Pick<ReturnType<typeof useTargetAvailability>, "allows" | "reason">;
function AttributeRow({ attr, tFn, availability }: { attr: TableAttribute; tFn: (key: string) => string; availability: TargetDisplay }) {
  const kind = attr.kind === "user_defined" ? "user_defined_attribute" : "column";
  const enabled = availability.allows(kind, attr.id);
  const { label: tl, color: tc } = typeInfo(attr.data_type);
  return (
    <div
      aria-disabled={!enabled}
      data-target-id={attr.id}
      title={enabled ? `${attr.name} · ${attr.data_type}` : availability.reason(kind, attr.id)}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 4,
        padding: "0 6px",
        lineHeight: "14px",
        position: "relative",
        ...(enabled ? {} : { color: palette.textSecondary, filter: "grayscale(1)", opacity: 0.65 }),
      }}
    >
      <span
        style={{
          minWidth: 20,
          fontSize: 8,
          fontWeight: 700,
          color: tc,
          fontFamily: font.mono,
          letterSpacing: 0,
          flexShrink: 0,
        }}
      >
        {tl}
      </span>
      <span
        style={{
          fontSize: 10,
          flex: 1,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
          color: attr.is_user_defined ? "#6B4C8A" : "#333333",
          fontStyle: attr.is_user_defined ? "italic" : "normal",
        }}
      >
        {attr.is_user_defined ? `${tFn("hierarchies.computedPrefix")}` : ""}
        {attr.name}
      </span>
    </div>
  );
}

const SECTION_HEADER_STYLE: React.CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 2,
  padding: "2px 4px 2px 2px",
  cursor: "pointer",
  fontSize: 9,
  fontWeight: 700,
  textTransform: "uppercase",
  letterSpacing: 0.2,
  color: "#5A6577",
  background: "#F2F7F4",
  borderTop: "1px solid #CBD5E1",
  userSelect: "none",
};

function OverlayChips({
  counts,
  fg,
  onOpenAggregates,
  onOpenPockets,
  tFn,
}: {
  counts: OverlayCounts;
  fg: string;
  onOpenAggregates: (e: React.MouseEvent) => void;
  onOpenPockets: (e: React.MouseEvent) => void;
  tFn: (key: string, vars?: Record<string, string | number>) => string;
}) {
  const chipBase: React.CSSProperties = {
    display: "inline-flex",
    alignItems: "center",
    gap: 2,
    padding: "0 4px",
    height: 13,
    borderRadius: 7,
    fontSize: 8,
    fontWeight: 700,
    lineHeight: "13px",
    background: "rgba(255,255,255,0.24)",
    color: fg,
    cursor: "pointer",
    userSelect: "none",
    flexShrink: 0,
  };
  return (
    <>
      {counts.aggregates > 0 && (
        <Tooltip title={tFn("erdNode.aggregatesCount", { count: counts.aggregates })}>
          <span
            role="button"
            aria-label={tFn("erdNode.aggregatesCount", { count: counts.aggregates })}
            style={chipBase}
            onClick={onOpenAggregates}
          >
            <BoltIcon sx={{ fontSize: 9 }} />
            {counts.aggregates}
          </span>
        </Tooltip>
      )}
      {counts.pockets > 0 && (
        <Tooltip title={tFn("erdNode.pocketsCount", { count: counts.pockets })}>
          <span
            role="button"
            aria-label={tFn("erdNode.pocketsCount", { count: counts.pockets })}
            style={chipBase}
            onClick={onOpenPockets}
          >
            <ViewCompactIcon sx={{ fontSize: 9 }} />
            {counts.pockets}
          </span>
        </Tooltip>
      )}
    </>
  );
}

function HierarchyGroupsBlock({
  groups,
  t,
  availability,
}: {
  availability: TargetDisplay;
  groups: HierarchyGroupOnTable[];
  t: (key: string, vars?: Record<string, string | number>) => string;
}) {
  if (groups.length === 0) return null;
  return (
    <div
      style={{
        borderBottom: "1px solid #CBD5E1",
        background: "#f4f8fb",
        padding: "2px 0",
      }}
    >
      {groups.map((g) => (
        <div key={g.id ?? g.name} aria-disabled={!availability.allows("hierarchy", g.id)} style={{ padding: "2px 6px", opacity: availability.allows("hierarchy", g.id) ? 1 : 0.45, filter: availability.allows("hierarchy", g.id) ? undefined : "grayscale(1)" }}>
          <div
            style={{
              fontSize: 9,
              fontWeight: 700,
              textTransform: "uppercase",
              letterSpacing: 0.2,
              color: "#2e5a88",
              lineHeight: "12px",
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
            }}
            title={t("erdNode.hierarchyLabel", { name: g.name })}
          >
            {t("erdNode.hierarchyLabel", { name: g.name })}
          </div>
          {g.levels.map((lvl) => (
            <div
              key={lvl.id ?? `${g.name}:${lvl.ordinal}:${lvl.column_name}`}
              aria-disabled={!availability.allows("hierarchy_level", lvl.id)}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 4,
                padding: "0 2px 0 4px",
                lineHeight: "13px",
                opacity: availability.allows("hierarchy_level", lvl.id) ? 1 : 0.45,
                filter: availability.allows("hierarchy_level", lvl.id) ? undefined : "grayscale(1)",
              }}
              title={availability.allows("hierarchy_level", lvl.id) ? `${lvl.name} · ${lvl.column_name}` : availability.reason("hierarchy_level", lvl.id)}
            >
              <span
                style={{
                  minWidth: 14,
                  height: 13,
                  fontSize: 8,
                  fontWeight: 700,
                  color: "#ffffff",
                  background: "#3A5EA8",
                  borderRadius: 7,
                  display: "inline-flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                  padding: "0 3px",
                }}
              >
                {lvl.ordinal}
              </span>
              <span
                style={{
                  fontSize: 10,
                  color: "#1a2d5a",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                  flex: 1,
                }}
              >
                {lvl.column_name}
              </span>
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}

function SegmentedList({
  attributes,
  segmentation,
  sectionOpen,
  onToggle,
  availability,
}: {
  availability: TargetDisplay;
  attributes: TableAttribute[];
  segmentation: SegmentationRefs;
  sectionOpen: Record<SegmentKey, boolean>;
  onToggle: (key: SegmentKey) => void;
}) {
  const t = useT();
  const buckets: Record<SegmentKey, TableAttribute[]> = {
    measures: [],
    dimensions: [],
    keys: [],
    levels: [],
    unused: [],
  };
  for (const attr of attributes) {
    buckets[segmentOf(attr.id, segmentation)].push(attr);
  }
  return (
    <>
      {SEGMENT_ORDER.map(({ key, label }) => {
        const rows = buckets[key];
        if (rows.length === 0) return null;
        const open = sectionOpen[key];
        const translatedLabel = t(label);
        return (
          <div key={key}>
            <div
              style={SECTION_HEADER_STYLE}
              onClick={(e) => {
                e.stopPropagation();
                onToggle(key);
              }}
              role="button"
              aria-expanded={open}
              aria-label={t("erdNode.sectionAriaLabel", { label: translatedLabel, count: rows.length })}
            >
              {open ? (
                <ExpandMoreIcon sx={{ fontSize: 12 }} />
              ) : (
                <ChevronRightIcon sx={{ fontSize: 12 }} />
              )}
              <span style={{ flex: 1 }}>{translatedLabel}</span>
              <span
                style={{
                  fontSize: 9,
                  fontWeight: 700,
                  color: "#5A6577",
                  background: "#ffffff",
                  padding: "0 4px",
                  borderRadius: 6,
                  border: "1px solid #CBD5E1",
                }}
              >
                {rows.length}
              </span>
            </div>
            {open && rows.map((attr) => <AttributeRow key={attr.id} attr={attr} tFn={t} availability={availability} />)}
          </div>
        );
      })}
    </>
  );
}

/** Lines the parts need at a font size, packing parts greedily per line. */
function nameLines(parts: string[], fontSize: number, width: number): number {
  const glyph = 0.6 * fontSize;
  let lines = 1;
  let used = 0;
  for (const part of parts) {
    const w = part.length * glyph;
    if (used > 0 && used + w > width) {
      lines += 1;
      used = w;
    } else {
      used += w;
    }
  }
  return lines;
}


/**
 * Zoomed-out card body: the table name, centred, readable on screen. The
 * font remains at the configured on-screen minimum divided by the zoom, but
 * its viewport is constrained to the existing card body. Truncated labels keep
 * the complete name available through focus and the native tooltip.
 */
export function ZoomedOutName({
  label,
  isFact,
  color,
  zoom,
  cardWidth,
  bodyHeight = 0,
}: {
  label: string;
  isFact: boolean;
  color: string;
  zoom: number;
  cardWidth: number;
  bodyHeight?: number;
}) {
  const parts = label.split("_");
  const fontSize = canvasView.zoomOutNameMinScreenPx / (zoom > 0 ? zoom : 1);
  // Keep text and its background inside the unchanged card geometry. When the
  // name cannot fit, clip only this viewport; keyboard focus and the native
  // title continue to expose the complete name without covering nearby edges.
  const labelWidth = Math.max(1, cardWidth);
  const labelHeight = Math.max(1, bodyHeight);
  return (
    <div
      data-testid="erd-zoomed-out-name"
      aria-label={label}
      title={label}
      tabIndex={0}
      style={{
        position: "absolute",
        left: "50%",
        top: "50%",
        width: labelWidth,
        height: labelHeight,
        boxSizing: "border-box",
        transform: "translate(-50%, -50%)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: "4px 8px",
        textAlign: "center",
        background: "#ffffff",
        color: isFact ? palette.primaryGreenDark : color,
        fontWeight: isFact ? 700 : 600,
        fontSize,
        lineHeight: 1.15,
        overflow: "hidden",
        overflowWrap: "anywhere",
        pointerEvents: "auto",
      }}
    >
      <span>
        {parts.map((p, i) => (
          <span key={i}>
            {p}
            {i < parts.length - 1 ? <>_<wbr /></> : null}
          </span>
        ))}
      </span>
    </div>
  );
}

function ERDTableNode({ id, data }: { id: string; data: ERDNodeData }) {
  const t = useT();
  const {
    table,
    projectId,
    modelId,
    segmentation,
    hierarchyGroups,
    overlay,
    dimmed,
    readOnly,
    lockedByRoute,
    joinHighlighted,
    pinned,
  } = data;
  const availability = useTargetAvailability(projectId, modelId);
  const context = useRef(availability.working.contextKey);
  context.current = availability.working.contextKey;
  const isResized = useStore(
    (s) => s.nodeInternals.get(id)?.style?.height !== undefined,
  );
  // Redesign D8: below the zoom-out threshold the card keeps its box, header,
  // position and size; only its body is covered by the table name. The
  // selectors return a boolean / stepped value so a node re-renders when it
  // crosses the threshold, not on every zoom frame.
  const zoomedOut = useStore((s) => s.transform[2] < canvasView.zoomOutThreshold);
  const zoomStep = useStore((s) => (zoomedOut ? Math.max(0.05, Math.floor(s.transform[2] * 20) / 20) : 1));
  const nodeWidth = useStore((s) => (zoomedOut ? s.nodeInternals.get(id)?.width ?? 0 : 0));
  const nodeHeight = useStore((s) => (zoomedOut ? s.nodeInternals.get(id)?.height ?? 0 : 0));
  const segmentationActive = table.table_type === "fact" && !!segmentation;
  const hasHierarchyOverlay =
    table.table_type !== "fact" &&
    !!hierarchyGroups &&
    hierarchyGroups.length > 0;
  const openPanel        = useBuilderStore((s) => s.openPanel);
  const isConnectingMode = useBuilderStore((s) => s.isConnectingMode);
  const [sectionOpen, setSectionOpen] = useState<Record<SegmentKey, boolean>>(() =>
    loadSectionState(table.id),
  );

  const toggleSection = (key: SegmentKey) => {
    setSectionOpen((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      saveSectionState(table.id, next);
      return next;
    });
  };
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorInitialTab, setEditorInitialTab] = useState<"table-details" | "classification">("table-details");
  // Every way into the table editor (the header name, Classify and Edit)
  // applies the same rule: not in a read-only view, and not for a table the
  // current view marks unavailable.
  const canOpenEditor = !readOnly && availability.allows("table", table.id);
  function openEditor(tab: "table-details" | "classification") {
    if (!canOpenEditor) return;
    setEditorInitialTab(tab);
    setEditorOpen(true);
  }
  const [dataOpen, setDataOpen] = useState(false);
  const [dataPage, setDataPage] = useState(0);
  const [totalRows, setTotalRows] = useState<number | null>(null);
  const [countLoading, setCountLoading] = useState(false);
  const [countError, setCountError] = useState<string | null>(null);

  // Read from the model-wide batch: a model-wide invalidation or a window
  // refocus refetches every card at once, and they share one request.
  const attributes = useCanvasTableAttributes(projectId, modelId, table.id);

  // Look up the source's connection id so the unified edit dialog can sync
  // physical columns from the live connection.
  const sources = useSources(projectId, modelId);
  const connectionId =
    sources.data?.find((s) => s.id === table.source_id)?.project_connection_id ?? null;

  const PAGE_SIZE = 50;

  // Bug-9896: raw source-table preview is modeller-and-above.
  const canPreviewData = canPerform("table.previewData");
  const rawPreviewAllowed = canPreviewData && !availability.scoped;
  useEffect(() => { setDataOpen(false); setTotalRows(null); setDataPage(0); setCountLoading(false); setCountError(null); }, [availability.working.contextKey]);

  const previewQuery = useQuery({
    queryKey: ["tablePreview", projectId, modelId, table.id, dataPage, availability.working.contextKey],
    queryFn: () => {
      availability.assertCurrent(availability.working.contextKey);
      if (!rawPreviewAllowed) throw new Error(t("workingTarget.rawPreview"));
      return modelTablesApi.preview(projectId, modelId, table.id, dataPage, PAGE_SIZE);
    },
    enabled: dataOpen && rawPreviewAllowed,
    staleTime: 30 * 1000,
  });

  function openDataDialog() {
    if (!rawPreviewAllowed) return;
    setDataPage(0);
    setTotalRows(null);
    setCountError(null);
    setDataOpen(true);
  }

  async function handleGetCount() {
    if (!rawPreviewAllowed) return;
    const captured = context.current;
    setCountLoading(true);
    setCountError(null);
    try {
      const res = await modelTablesApi.preview(projectId, modelId, table.id, 0, 1, true);
      if (context.current === captured) setTotalRows(res.total_rows ?? null);
    } catch (error) {
      // The button returns to idle so the user can retry; the message says why
      // there is no count.
      if (context.current === captured) {
        setCountError(t("erdNode.rowCountFailed", { error: extractApiError(error, t("erdTableNode.unknownError")) }));
      }
    } finally {
      if (context.current === captured) setCountLoading(false);
    }
  }

  const h = nodeHeader[table.table_type] ?? FALLBACK_HEADER;
  const label = table.alias ?? table.display_name;
  const showPhysicalSubtitle =
    table.alias &&
    table.physical_name &&
    table.alias !== table.physical_name;

  return (
    <>
      <NodeResizer
        minWidth={MIN_TABLE_WIDTH}
        minHeight={MIN_TABLE_HEIGHT}
        isVisible={!readOnly && !lockedByRoute}
        lineStyle={{ borderColor: "transparent" }}
        handleStyle={{
          width: 12,
          height: 12,
          borderRadius: 2,
          background: "transparent",
          border: "none",
        }}
        onResizeEnd={(_e, params) => {
          if (readOnly || lockedByRoute) return;
          window.dispatchEvent(
            new CustomEvent("node-resize-end", {
              detail: { id, w: params.width, h: params.height },
            }),
          );
        }}
      />
      <div
        style={{
          width: "100%",
          height: isResized ? "100%" : "auto",
          display: "flex",
          flexDirection: "column",
          background: "#ffffff",
          // Locked reads as locked at a glance, in the same colour a locked
          // relationship uses, so one colour means one idea across the canvas.
          border: pinned
            ? `1px solid ${LOCKED_ACCENT}`
            : joinHighlighted
              ? "1px solid #D4AF37"
              : `1px solid ${h.border}`,
          borderRadius: 2,
          fontSize: 10,
          fontFamily: font.sans,
          boxShadow: joinHighlighted
            ? "0 0 0 2px rgba(212,175,55,0.35), 0 1px 2px rgba(0,0,0,0.06)"
            : pinned
              ? `0 0 0 2px ${LOCKED_ACCENT_SOFT}, 0 1px 2px rgba(0,0,0,0.06)`
              : "0 1px 2px rgba(0,0,0,0.06)",
          overflow: zoomedOut ? "visible" : "hidden",
          position: "relative",
          ...(dimmed
            ? { opacity: 0.35, filter: "grayscale(100%)" }
            : {}),
        }}
        aria-label={
          dimmed
            ? t("erdNode.excludedByPersona", { label: label ?? "" })
            : joinHighlighted
              ? t("erdNode.joinEndpoint", { label: label ?? "" })
              : pinned
                ? t("erdNode.pinnedTable", { label: label ?? "" })
                : (label ?? "")
        }
        data-join-highlighted={joinHighlighted ? "true" : undefined}
        data-pinned={pinned ? "true" : undefined}
        data-testid={`node-${table.physical_name ?? id}`}
      >
        <PerimeterHandles connecting={isConnectingMode && availability.allows("table", table.id, true)} />

        {/* Position-locked indicator: the same padlock a locked relationship
            draws, in the same colour, top-right and clear of the resize
            handles. One glyph and one colour for one idea. */}
        {pinned && (
          <svg
            width={12} height={12} viewBox="0 0 12 12" aria-hidden="true"
            style={{ position: "absolute", top: 3, right: 3, pointerEvents: "none" }}
          >
            <rect x={2.5} y={5.5} width={7} height={5.2} rx={1} fill="#ffffff"
                  stroke={LOCKED_ACCENT} strokeWidth={1.2} />
            <path d="M4.2 5.5 L4.2 3.9 A 1.8 1.8 0 0 1 7.8 3.9 L7.8 5.5"
                  fill="none" stroke={LOCKED_ACCENT} strokeWidth={1.2} />
          </svg>
        )}

        <div
          style={{
            background: h.bg,
            borderBottom: `1px solid ${h.border}`,
            padding: "2px 5px 2px 7px",
            display: "flex",
            alignItems: "center",
            gap: 3,
            color: h.headerTextColor,
          }}
        >
          <span
            role={canOpenEditor ? "button" : undefined}
            title={canOpenEditor ? t("erdNode.viewTableDetails") : (label ?? "")}
            onClick={(e) => {
              e.stopPropagation();
              if (canOpenEditor && !isConnectingMode) openEditor("table-details");
            }}
            style={{
              flex: 1,
              display: "flex",
              flexDirection: "column",
              overflow: "hidden",
              cursor: canOpenEditor && !isConnectingMode ? "pointer" : "default",
            }}
          >
            <span style={{ fontWeight: 600, fontSize: 10, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
              {label}
            </span>
            {showPhysicalSubtitle && (
              <span style={{ fontWeight: 400, fontSize: 8, opacity: 0.65, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                {table.physical_name}
              </span>
            )}
          </span>
          {overlay && (overlay.aggregates > 0 || overlay.pockets > 0) && (
            <OverlayChips
              counts={overlay}
              fg={h.headerTextColor}
              onOpenAggregates={(e) => {
                e.stopPropagation();
                openPanel("aggregates");
              }}
              onOpenPockets={(e) => {
                e.stopPropagation();
                openPanel("pockets");
              }}
              tFn={t}
            />
          )}
          {/* Bug-9896: the raw source preview is a modelling surface
              (modeller+); a viewer must not be offered a dead button. */}
          {canPreviewData && (
            <Tooltip title={availability.scoped ? t("workingTarget.rawPreview") : t("erdNode.viewData")}>
              <span><IconButton size="small" aria-label={t("erdNode.viewTableData")} disabled={!rawPreviewAllowed} onClick={openDataDialog} sx={{ p: 0.25 }}>
                <TableRowsIcon fontSize="inherit" />
              </IconButton></span>
            </Tooltip>
          )}
          {!readOnly && (
            <Tooltip title={t("erdNode.classify")}>
              <span><IconButton
                size="small"
                aria-label={t("erdNode.classifyTable")}
                disabled={!canOpenEditor}
                onClick={() => openEditor("classification")}
                sx={{ p: 0.25 }}
              >
                <AutoFixHighIcon fontSize="inherit" />
              </IconButton></span>
            </Tooltip>
          )}
          {!readOnly && (
            <Tooltip title={t("erdNode.editTable")}>
              <span><IconButton
                size="small"
                aria-label={t("erdNode.editTable")}
                disabled={!canOpenEditor}
                onClick={() => openEditor("table-details")}
                sx={{ p: 0.25 }}
              >
                <EditIcon fontSize="inherit" />
              </IconButton></span>
            </Tooltip>
          )}
          <span
            style={{
              background: h.badgeBg,
              color: h.badgeColor,
              fontSize: 7,
              fontWeight: 700,
              padding: "1px 3px",
              borderRadius: 2,
              whiteSpace: "nowrap",
              flexShrink: 0,
            }}
          >
            {tableTypeBadge(t, table.table_type)}
          </span>
        </div>

        <div
          style={{ flex: "1 1 auto", minHeight: 0, display: "flex", flexDirection: "column", position: "relative" }}
        >
        <div
          aria-hidden={zoomedOut ? true : undefined}
          style={{
            flex: "1 1 auto",
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            ...(zoomedOut ? { visibility: "hidden" as const } : {}),
          }}
        >
        {hasHierarchyOverlay && (
          <HierarchyGroupsBlock groups={hierarchyGroups!} t={t} availability={availability} />
        )}
        <div
          style={{
            flex: "1 1 auto",
            minHeight: 0,
            maxHeight: isResized
              ? "none"
              : segmentationActive
                ? 280
                : hasHierarchyOverlay
                  ? 200
                  : 168,
            overflowY: "auto",
            overflowX: "hidden",
            padding: "1px 0",
          }}
        >
          {attributes.isLoading && (
            <div style={{ padding: "6px 10px", color: "#90a4ae", fontSize: 11 }}>
              {t("erdNode.loadingAttributes")}
            </div>
          )}
          {attributes.isError && (
            <div style={{ padding: "4px 10px", color: "#e53935", fontSize: 10 }}>
              {t("erdNode.couldNotLoadAttributes")}
            </div>
          )}
          {attributes.data &&
            (segmentationActive ? (
              <SegmentedList
                availability={availability}
                attributes={attributes.data}
                segmentation={segmentation!}
                sectionOpen={sectionOpen}
                onToggle={toggleSection}
              />
            ) : (
              attributes.data.map((attr: TableAttribute) => (
                <AttributeRow key={attr.id} attr={attr} tFn={t} availability={availability} />
              ))
            ))}
        </div>
        </div>
        {zoomedOut && (
          <ZoomedOutName
            label={label ?? table.physical_name ?? ""}
            isFact={table.table_type === "fact"}
            color={h.headerTextColor}
            zoom={zoomStep}
            cardWidth={nodeWidth}
            // The header band is about 24 px; the name fills the body below it.
            bodyHeight={Math.max(0, nodeHeight - 24)}
          />
        )}
        </div>
      </div>

      {/* ── View Data dialog ─────────────────────────────────────────── */}
      <Dialog
        open={dataOpen && rawPreviewAllowed}
        onClose={() => setDataOpen(false)}
        maxWidth="xl"
        fullWidth
        PaperProps={{ sx: { height: "80vh", display: "flex", flexDirection: "column" } }}
      >
        <DialogTitle sx={{ pb: 1 }}>
          <Box display="flex" alignItems="center" gap={1}>
            <TableRowsIcon fontSize="small" />
            <span>{label}</span>
            <Typography variant="caption" color="text.secondary" sx={{ ml: 1 }}>
              {table.physical_name}
            </Typography>
          </Box>
        </DialogTitle>

        <DialogContent sx={{ flex: 1, overflow: "hidden", display: "flex", flexDirection: "column", p: 1 }}>
          {previewQuery.isLoading && (
            <Box display="flex" justifyContent="center" alignItems="center" flex={1}>
              <CircularProgress />
            </Box>
          )}
          {previewQuery.isError && (
            <Alert severity="error">
              {t("erdNode.failedToLoadData", { error: (previewQuery.error as any)?.response?.data?.detail ?? t("erdTableNode.unknownError") })}
            </Alert>
          )}
          {previewQuery.data && (
            <TableContainer sx={{ flex: 1, overflow: "auto" }}>
              <Table size="small" stickyHeader>
                <TableHead>
                  <TableRow>
                    {previewQuery.data.columns.map((col) => (
                      <TableCell
                        key={col}
                        sx={{
                          fontWeight: 700,
                          fontSize: 12,
                          whiteSpace: "nowrap",
                          bgcolor: "grey.100",
                          py: 0.75,
                        }}
                      >
                        {col}
                      </TableCell>
                    ))}
                  </TableRow>
                </TableHead>
                <TableBody>
                  {previewQuery.data.rows.map((row, ri) => (
                    <TableRow key={ri} hover>
                      {previewQuery.data!.columns.map((col) => {
                        const val = row[col];
                        return (
                          <TableCell
                            key={col}
                            sx={{
                              fontSize: 11,
                              maxWidth: 220,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                              py: 0.5,
                              color: val === null ? "text.disabled" : "text.primary",
                            }}
                          >
                            {val === null ? t("erdTableNode.nullDisplay") : String(val)}
                          </TableCell>
                        );
                      })}
                    </TableRow>
                  ))}
                  {previewQuery.data.rows.length === 0 && (
                    <TableRow>
                      <TableCell
                        colSpan={previewQuery.data.columns.length || 1}
                        align="center"
                        sx={{ color: "text.secondary", py: 3 }}
                      >
                        {t("erdNode.noRowsReturned")}
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </DialogContent>

        <DialogActions sx={{ px: 2, py: 1, borderTop: 1, borderColor: "divider", flexWrap: "wrap", gap: 1 }}>
          {/* Row count section */}
          <Box display="flex" alignItems="center" gap={1} mr="auto">
            {totalRows !== null ? (
              <Typography variant="body2" color="text.secondary">
                {t("erdNode.totalRows", { count: totalRows.toLocaleString() })}
              </Typography>
            ) : (
              <>
                <Button
                  size="small"
                  variant="outlined"
                  onClick={handleGetCount}
                  disabled={countLoading || !rawPreviewAllowed}
                  startIcon={countLoading ? <CircularProgress size={14} /> : undefined}
                >
                  {countLoading ? t("erdNode.countingRows") : t("erdNode.getTotalRowCount")}
                </Button>
                {countError && (
                  <Typography variant="body2" color="error" role="alert">
                    {countError}
                  </Typography>
                )}
              </>
            )}
          </Box>

          {/* Pagination */}
          <Box display="flex" alignItems="center" gap={1}>
            <Typography variant="caption" color="text.secondary">
              {t("erdNode.pageLabel", { page: String(dataPage + 1) })}
              {previewQuery.data
                ? ` · ${t("erdNode.rowsOnPage", { count: previewQuery.data.rows.length })}`
                : ""}
            </Typography>
            <Button
              size="small"
              disabled={!rawPreviewAllowed || dataPage === 0 || previewQuery.isFetching}
              onClick={() => setDataPage((p) => p - 1)}
            >
              {t("erdNode.previous")}
            </Button>
            <Button
              size="small"
              disabled={!rawPreviewAllowed || !previewQuery.data?.has_more || previewQuery.isFetching}
              onClick={() => setDataPage((p) => p + 1)}
            >
              {t("erdNode.next")}
            </Button>
          </Box>

          <Button onClick={() => setDataOpen(false)}>{t("erdNode.close")}</Button>
        </DialogActions>
      </Dialog>

      {/* ── Unified table edit dialog (general / columns / attributes) ─ */}
      {editorOpen && (
        <TableEditDialog
          open={editorOpen}
          onClose={() => setEditorOpen(false)}
          projectId={projectId}
          modelId={modelId}
          sourceId={table.source_id}
          table={table}
          connectionId={connectionId}
          initialTab={editorInitialTab}
        />
      )}
    </>
  );
}

export default memo(ERDTableNode);
