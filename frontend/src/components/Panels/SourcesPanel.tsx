import { useEffect, useDeferredValue, useMemo, useRef, useState } from "react";
import { safeLocalGet } from "../../utils/safeLocalStorage";
import { useParams } from "react-router-dom";
import { invalidateModelScopedCaches } from "../Builder/modelCacheInvalidation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Checkbox,
  Collapse,
  CircularProgress,
  Divider,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  IconButton,
  InputAdornment,
  InputLabel,
  Link,
  List,
  ListItem,
  ListItemText,
  MenuItem,
  Select,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import BarChartIcon from "@mui/icons-material/BarChart";
import CalendarMonthIcon from "@mui/icons-material/CalendarMonth";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import EditIcon from "@mui/icons-material/Edit";
import ClearIcon from "@mui/icons-material/Clear";
import CallSplitIcon from "@mui/icons-material/CallSplit";
import DeleteIcon from "@mui/icons-material/Delete";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import SearchIcon from "@mui/icons-material/Search";
import TableChartIcon from "@mui/icons-material/TableChart";
import TableRowsIcon from "@mui/icons-material/TableRows";
import {
  connectionsApi,
  modelTablesApi,
  optimizerApiClient,
  sourcesApi,
  dimensionsApi,
  measuresApi,
  tableAttributesApi,
} from "../../api/client";
import { useConnections, useSources, useTargetAvailability } from "../../api/hooks";
import CalendarTableDialog from "../CalendarTableDialog";
import StatisticsPanel from "./StatisticsPanel";
import TableEditDialog, { type TableEditTab } from "./TableEditDialog";
import AliasMapDialog from "./AliasMapDialog";
import TargetPanel from "./TargetPanel";
import DataPreviewPanel from "../Builder/DataPreviewPanel";
import { canPerform } from "../../auth/explorerPrivileges";
import { useConfirm } from "../Confirm";
import { useBuilderStore } from "../../store/builderStore";
import { ui } from "../../theme/tokens";
import type {
  Connection,
  ModelTable,
  ModelTableCreate,
  ProfiledTable,
  SourceCreate,
  SourceRepointConfirmation,
  SourceUpdate,
} from "../../api/types";
import { useT } from "../../i18n";

function repointConfirmation(error: unknown): SourceRepointConfirmation | null {
  const detail = (error as { response?: { status?: number; data?: { detail?: unknown } } })
    ?.response?.data?.detail as SourceRepointConfirmation | undefined;
  return detail?.code === "SOURCE_REPOINT_CONFIRMATION_REQUIRED" ? detail : null;
}

/* ------------------------------------------------------------------ */
/* Discovered table from the backend                                  */
/* ------------------------------------------------------------------ */
export interface DiscoveredTable {
  schema: string;
  table: string;
  type: string;
}

export interface DiscoverTablesResponse {
  tables: DiscoveredTable[];
  truncated: boolean;
}

const TRUNCATION_SCHEMA = "__tessallite__";

/** F-014-05 / G-014-02 / Bug-9290: truncation is a flag, never a selectable table.
 *  A real table named `__truncated__` in a normal schema stays selectable.
 *  `NOTICE` is not a catalogue table_type, so it cannot collide. */
export function isTruncationMarker(row: Pick<DiscoveredTable, "schema" | "table" | "type">): boolean {
  return row.schema === TRUNCATION_SCHEMA || row.type === "NOTICE";
}

export function selectableDiscoveredTables(rows: DiscoveredTable[]): DiscoveredTable[] {
  return rows.filter((row) => !isTruncationMarker(row));
}

/** Accept both the structured `{tables, truncated}` payload and a legacy list. */
export function normalizeDiscoverTablesResponse(
  data: DiscoverTablesResponse | DiscoveredTable[] | undefined | null,
): DiscoverTablesResponse {
  if (!data) {
    return { tables: [], truncated: false };
  }
  if (Array.isArray(data)) {
    const truncated = data.some(isTruncationMarker);
    return { tables: selectableDiscoveredTables(data), truncated };
  }
  const rawTables = Array.isArray(data.tables) ? data.tables : [];
  // Bug-9291/9292: OR the sentinel scan into `truncated` exactly like the array
  // branch and the backend `normalize_discover_payload`, so a `__tessallite__`
  // sentinel row inside `tables` still flags truncation even when the explicit
  // `truncated` field is absent/false.
  const truncated = Boolean(data.truncated) || rawTables.some(isTruncationMarker);
  return { tables: selectableDiscoveredTables(rawTables), truncated };
}

/** F-014-06 / Bug-8640: persist profiled nullability, never a hardcoded true. */
export function classifiedColumnsToSyncPayload(
  columns: Array<{
    column_name: string;
    data_type: string;
    is_nullable: boolean;
    is_primary_key?: boolean;
    source_collation?: string | null;
  }>,
) {
  return columns.map((c) => ({
    column_name: c.column_name,
    data_type: c.data_type,
    is_nullable: c.is_nullable,
    is_primary_key: c.is_primary_key,
    source_collation: c.source_collation,
  }));
}

function defaultSchemaValue(sourceType: string) {
  if (sourceType === "postgresql" || sourceType === "redshift") return "public";
  // Hadoop/Spark Hive default namespace — also accept the legacy "jdbc"
  // label for connections created before Phase C unification.
  if (sourceType === "hadoop_spark" || sourceType === "jdbc") return "default";
  if (sourceType === "snowflake") return "PUBLIC";
  if (sourceType === "databricks") return "default";
  if (sourceType === "sqlserver") return "dbo";
  return "";
}

function schemaLabel(sourceType: string) {
  return sourceType === "bigquery" ? "Dataset" : "Schema";
}

function getSourceSchema(config?: Record<string, unknown>) {
  const value = config?.schema ?? config?.dataset;
  return typeof value === "string" ? value : null;
}

function storedLowCardinalityThreshold(): number | undefined {
  const raw = safeLocalGet("builder.settings.lowCardinalityThreshold", "");
  if (!raw) return undefined;
  const n = parseInt(raw, 10);
  return isNaN(n) || n <= 0 ? undefined : n;
}

/* Bug-10643: the modeller confirms each column's role and each measure's
 * aggregation in the review step. */
type ProfileAgg = "sum" | "avg" | "count" | "min" | "max";
const PROFILE_ROLES = ["measure", "dimension", "time_dimension", "ignore"] as const;
const PROFILE_AGGS: ProfileAgg[] = ["sum", "avg", "count", "min", "max"];

/* ------------------------------------------------------------------ */
/* Table type display helpers                                         */
/* ------------------------------------------------------------------ */
const TABLE_TYPE_LABELS: Record<string, string> = {
  fact: "tableType.fact",
  dim_aggregate: "tableType.dimAggregate",
  dim_detail: "tableType.dimDetail",
  unclassified: "tableType.unclassified",
  calendar: "tableType.calendar",
};
// Bug-11523: the create API accepts only fact | dim_aggregate | dim_detail
// (calendar for direct aliases). A table added without a classification gets
// the documented default, as catalog import does; the modeller changes it from
// the table's type selector.
const DEFAULT_TABLE_TYPE = "dim_detail";
/** Profiling counts above 2^53 arrive with an exact string (Bug-11514). */
export function formatProfileCount(value: number | null | undefined, exact?: string | null) {
  if (exact) return BigInt(exact).toLocaleString();
  return value?.toLocaleString();
}

/** A registered table's result is identified by its id; a discovered table by its location. */
function profiledTableKey(pt: ProfiledTable): string {
  return pt.model_table_id ?? discoveryKey(pt);
}

function discoveryKey(row: { schema: string | null; table: string }) {
  return JSON.stringify([row.schema, row.table]);
}

/**
 * The physical name a discovered relation is registered under, or null when
 * the stored name cannot keep it. A registered physical name holds one to
 * three dot-separated identifiers (registered_relation in
 * shared/connector_qualify.py), so a schema or table name that itself
 * contains a dot would be read back as different identifiers. A BigQuery
 * dataset qualifier written as project.dataset is two identifiers.
 */
export function registeredPhysicalName(
  sourceType: string,
  row: { schema: string | null; table: string },
): string | null {
  const qualifier = row.schema ? (sourceType === "bigquery" ? row.schema.split(".") : [row.schema]) : [];
  const parts = [...qualifier, row.table];
  if (parts.length > 3 || parts.some((part) => !part || part.includes("."))) return null;
  return parts.join(".");
}

function tableTypeLabel(type: string, t: (key: string) => string) {
  const key = TABLE_TYPE_LABELS[type];
  return key ? t(key) : type;
}

/* ------------------------------------------------------------------ */
/* Table discovery + classification component                         */
/* ------------------------------------------------------------------ */
export function SourceTables({
  projectId,
  modelId,
  sourceId,
  sourceType,
  connectionId,
  initialSchema,
  autoDiscover = false,
}: {
  projectId: string;
  modelId: string;
  sourceId: string;
  sourceType: string;
  connectionId: string;
  initialSchema?: string;
  autoDiscover?: boolean;
}) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const [showDiscover, setShowDiscover] = useState(autoDiscover);
  const [schemaFilter, setSchemaFilter] = useState(initialSchema ?? "");
  const [tableFilter, setTableFilter] = useState("");
  const [committedTable, setCommittedTable] = useState("");
  const [selected, setSelected] = useState(new Map<string, DiscoveredTable>());
  const [profileResults, setProfileResults] = useState<ProfiledTable[] | null>(null);
  const [classifyStep, setClassifyStep] = useState(0); // 0=select, 1=review
  const [editDialog, setEditDialog] = useState<{ tableId: string; initialTab: TableEditTab } | null>(null);
  const [previewTable, setPreviewTable] = useState<ModelTable | null>(null);
  // Bug-9896: raw source-table preview is modeller-and-above.
  const canPreviewData = canPerform("table.previewData");
  const [createAliasDialog, setCreateAliasDialog] = useState<{ table: ModelTable } | null>(null);
  const [newAlias, setNewAlias] = useState("");
  const [newAliasDisplayName, setNewAliasDisplayName] = useState("");
  const [tableSearch, setTableSearch] = useState("");
  const deferredSearch = useDeferredValue(tableSearch);
  const [duplicateWarning, setDuplicateWarning] = useState<{
    duplicates: { physicalName: string; existingAlias: string }[];
    pendingAction: "add" | "classify";
  } | null>(null);
  const [showAutoAnalyzePrompt, setShowAutoAnalyzePrompt] = useState(false);
  const [pendingAutoAnalyzeTables, setPendingAutoAnalyzeTables] = useState<{ id: string }[]>([]);
  // Bug-10643: when set, the review step applies the confirmed roles to these
  // already-added tables instead of creating new ones.
  const [reviewExistingTables, setReviewExistingTables] = useState<{ id: string }[] | null>(null);
  const focusedTableId  = useBuilderStore((s) => s.focusedTableId);
  const clearFocusedTable = useBuilderStore((s) => s.clearFocusedTable);
  // Bug-5301: gate mutating controls in the table list under readOnly mode.
  const stReadOnly = useBuilderStore((s) => s.readOnly);
  const rowRefs = useRef<Record<string, HTMLLIElement | null>>({});

  useEffect(() => {
    setSchemaFilter(initialSchema ?? "");
  }, [initialSchema]);

  const tables = useQuery({
    queryKey: ["modelTables", projectId, modelId, sourceId],
    queryFn: () => modelTablesApi.list(projectId, modelId, sourceId),
  });
  const editingTable = tables.data?.find((table) => table.id === editDialog?.tableId);

  const filteredTables = useMemo(() => {
    const all = tables.data ?? [];
    if (!deferredSearch) return all;
    const q = deferredSearch.toLowerCase();
    return all.filter(
      (t) =>
        t.display_name.toLowerCase().includes(q) ||
        t.physical_name.toLowerCase().includes(q) ||
        (t.alias && t.alias.toLowerCase().includes(q)),
    );
  }, [tables.data, deferredSearch]);

  // Canvas → Sources focus enhancement: when a node click sets focusedTableId
  // and that table belongs to this source, scroll the row into view and clear
  // the highlight after a short delay.
  useEffect(() => {
    if (!focusedTableId) return;
    const ownsRow = (tables.data ?? []).some((t) => t.id === focusedTableId);
    if (!ownsRow) return;
    const el = rowRefs.current[focusedTableId];
    if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
    const timer = window.setTimeout(() => clearFocusedTable(), 1500);
    return () => window.clearTimeout(timer);
  }, [focusedTableId, tables.data, clearFocusedTable]);

  const [discoverKey, setDiscoverKey] = useState(autoDiscover ? 1 : 0);
  // A profile belongs to the selection it was started for; a scan or a changed
  // selection discards it.
  const discoveryGeneration = useRef(0);
  const [committedSchema, setCommittedSchema] = useState(initialSchema ?? "");
  const discovery = useQuery({
    queryKey: ["discoverTables", projectId, connectionId, committedSchema, committedTable, discoverKey],
    queryFn: () =>
      connectionsApi.discoverTables(
        projectId, connectionId, committedSchema || undefined, committedTable || undefined,
      ),
    enabled: showDiscover && discoverKey > 0 && !availability.scoped,
  });

  useEffect(() => {
    setPreviewTable(null);
    setProfileResults(null);
    setClassifyStep(0);
    setReviewExistingTables(null);
  }, [availability.contextKey]);

  function triggerDiscover() {
    if (availability.scoped) return;
    setShowDiscover(true);
    const schema = initialSchema ?? "";
    setSchemaFilter(schema);
    setCommittedSchema(schema);
    setTableFilter("");
    setCommittedTable("");
    setSelected(new Map());
    setProfileResults(null);
    setClassifyStep(0);
    discoveryGeneration.current += 1;
    setDiscoverKey((k) => k + 1);
  }

  function runDiscovery() {
    if (availability.scoped) return;
    setCommittedSchema(schemaFilter);
    setCommittedTable(tableFilter);
    setSelected(new Map());
    setProfileResults(null);
    setClassifyStep(0);
    discoveryGeneration.current += 1;
    setDiscoverKey((k) => k + 1);
  }

  function toggleTable(row: DiscoveredTable) {
    const key = discoveryKey(row);
    if (availability.scoped) return;
    discoveryGeneration.current += 1;
    setSelected((prev) => {
      const next = new Map(prev);
      if (next.has(key)) next.delete(key);
      else next.set(key, row);
      return next;
    });
  }

  function findDuplicates(selectedNames: string[]) {
    const existing = tables.data ?? [];
    const dupes: { physicalName: string; existingAlias: string }[] = [];
    for (const name of selectedNames) {
      const match = existing.find((t) => t.physical_name === name);
      if (match) dupes.push({ physicalName: name, existingAlias: match.alias });
    }
    return dupes;
  }

  // Profile/classify selected tables
  const profileMutation = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("table", undefined);
      const contextKey = availability.contextKey;
      const generation = discoveryGeneration.current;
      const superseded = () => generation !== discoveryGeneration.current;
      const toProfile = Array.from(selected.values(), ({ schema, table }) => ({ schema, table }));
      const result = await connectionsApi.profileTables(projectId, connectionId, toProfile).catch((error: unknown) => {
        if (superseded()) return null;
        throw error;
      });
      if (superseded()) return null;
      availability.assertCurrent(contextKey);
      return result;
    },
    onSuccess: (data) => {
      if (!data) return;
      setProfileResults(data);
      setClassifyStep(1);
    },
  });

  // Bug-10643: create the measures and dimensions the modeller confirmed in the
  // review step. Roles and aggregations come from the review state (profiling
  // suggests from types, declared keys and cardinality, never names).
  async function createReviewedFields(
    tableId: string,
    columns: ProfiledTable["columns"],
    onError: (e: unknown) => void,
    contextKey: string,
  ) {
    for (const col of columns) {
      availability.assertCurrent(contextKey);
      availability.assertAvailable(col.suggested_role === "measure" ? "measure" : "dimension", undefined);
      if (col.suggested_role === "measure") {
        await measuresApi
          .create(projectId, modelId, {
            name: col.column_name,
            display_name: col.column_name.replace(/_/g, " "),
            source_table_id: tableId,
            source_column_name: col.column_name,
            default_agg: (col.suggested_agg as ProfileAgg | null) ?? "sum",
            data_type: col.data_type,
            is_additive: true,
          })
          .catch(onError);
      } else if (col.suggested_role === "dimension" || col.suggested_role === "time_dimension") {
        await dimensionsApi
          .create(projectId, modelId, {
            name: col.column_name,
            display_name: col.column_name.replace(/_/g, " "),
            source_table_id: tableId,
            source_column_name: col.column_name,
            data_type: col.data_type,
            is_time_dim: col.suggested_role === "time_dimension",
          })
          .catch(onError);
      }
    }
  }

  function updateReviewedColumn(
    key: string,
    columnName: string,
    patch: Partial<ProfiledTable["columns"][number]>,
  ) {
    setProfileResults((prev) =>
      prev
        ? prev.map((p) =>
            profiledTableKey(p) === key
              ? {
                  ...p,
                  columns: p.columns.map((c) =>
                    c.column_name === columnName ? { ...c, ...patch } : c,
                  ),
                }
              : p,
          )
        : prev,
    );
  }

  // Add tables with classification + auto-create dimensions/measures
  const addClassified = useMutation({
    mutationFn: async () => {
      const contextKey = availability.contextKey;
      availability.assertCurrent(contextKey);
      availability.assertAvailable("table", undefined);
      if (!profileResults) return;
      const errors: string[] = [];

      for (const profiled of profileResults) {
        const physName = registeredPhysicalName(sourceType, profiled);
        if (!physName) {
          errors.push(`${profiled.table} (${t("sources.dottedNameNotRegistrable")})`);
          continue;
        }
        let tbl: { id: string } | undefined;
        try {
          availability.assertCurrent(contextKey);
          availability.assertAvailable("table", undefined);
          tbl = await modelTablesApi.create(projectId, modelId, sourceId, {
            table_type: profiled.classification === "unclassified" ? DEFAULT_TABLE_TYPE : profiled.classification,
            physical_name: physName,
            display_name: profiled.table,
          });

          availability.assertCurrent(contextKey);
          availability.assertAvailable("column", undefined);
          await tableAttributesApi.syncColumns(
            projectId,
            modelId,
            tbl.id,
            classifiedColumnsToSyncPayload(profiled.columns),
          );

          await createReviewedFields(tbl.id, profiled.columns, () => {
            /* ignore duplicates */
          }, contextKey);
        } catch (err: any) {
          if (tbl) {
            await modelTablesApi
              .delete(projectId, modelId, sourceId, tbl.id)
              .catch((e: unknown) => console.warn("Source panel operation failed:", e));
          }
          const detail = err?.response?.data?.detail;
          const reason = typeof detail === "string" ? detail : err?.message ?? "unknown error";
          errors.push(`${profiled.table} (${reason})`);
        }
      }

      await qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      await qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
      await qc.refetchQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      await qc.refetchQueries({ queryKey: ["allModelTables", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      availability.assertCurrent(contextKey);
      availability.assertAvailable("table", undefined);
      optimizerApiClient
        .refreshSourceStatistics(sourceId, undefined, storedLowCardinalityThreshold())
        .then(() => { qc.invalidateQueries({ queryKey: ["source-statistics", sourceId] }); })
        .catch((e) => { console.warn("auto-refresh source statistics failed:", e); });

      if (errors.length > 0) {
        throw new Error(
          `Failed to add: ${errors.join(", ")}. Successfully added tables were kept.`,
        );
      }
    },
    onSuccess: () => {
      setShowDiscover(false);
      setSelected(new Map());
      setProfileResults(null);
      setClassifyStep(0);
    },
  });

  // Simple add without profiling. Creates every selected table, then
  // discovers and syncs columns. If column discovery returns empty or fails,
  // the table is deleted to avoid orphan zero-column rows.
  const [addTablesWarnings, setAddTablesWarnings] = useState<string[]>([]);
  const addTables = useMutation({
    mutationFn: async () => {
      const contextKey = availability.contextKey;
      availability.assertCurrent(contextKey);
      availability.assertAvailable("table", undefined);
      const createErrors: string[] = [];
      const colWarnings: string[] = [];
      const addedTables: { id: string }[] = [];

      for (const row of selected.values()) {
        const displayName = row.table;
        const physicalName = registeredPhysicalName(sourceType, row);
        if (!physicalName) {
          createErrors.push(`${displayName}: ${t("sources.dottedNameNotRegistrable")}`);
          continue;
        }
        const data: ModelTableCreate = {
          table_type: DEFAULT_TABLE_TYPE,
          physical_name: physicalName,
          display_name: displayName,
        };
        let tbl: { id: string } | undefined;
        try {
          availability.assertCurrent(contextKey);
          availability.assertAvailable("table", undefined);
          tbl = await modelTablesApi.create(projectId, modelId, sourceId, data);
        } catch (err: any) {
          const detail =
            err?.response?.data?.detail ??
            err?.message ??
            "unknown error";
          createErrors.push(`${displayName}: ${detail}`);
          continue;
        }

        try {
          availability.assertCurrent(contextKey);
          availability.assertAvailable("column", undefined);
          await tableAttributesApi.syncColumns(projectId, modelId, tbl.id);
          addedTables.push({ id: tbl.id });
        } catch {
          await modelTablesApi
            .delete(projectId, modelId, sourceId, tbl.id)
            .catch((e: unknown) => console.warn("Source panel operation failed:", e));
          colWarnings.push(displayName);
        }
      }

      await qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      await qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
      await qc.refetchQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      await qc.refetchQueries({ queryKey: ["allModelTables", projectId, modelId] });
      availability.assertCurrent(contextKey);
      availability.assertAvailable("table", undefined);
      optimizerApiClient
        .refreshSourceStatistics(sourceId, undefined, storedLowCardinalityThreshold())
        .then(() => { qc.invalidateQueries({ queryKey: ["source-statistics", sourceId] }); })
        .catch((e) => { console.warn("auto-refresh source statistics failed:", e); });

      if (createErrors.length > 0) {
        throw new Error(createErrors.join("\n"));
      }
      return { colWarnings, addedTables };
    },
    onSuccess: (result) => {
      const { colWarnings, addedTables } = result ?? {};
      setAddTablesWarnings(colWarnings ?? []);
      if (!colWarnings?.length) {
        setSelected(new Map());
        if (addedTables && addedTables.length > 0) {
          setPendingAutoAnalyzeTables(addedTables);
          setShowAutoAnalyzePrompt(true);
        } else {
          setShowDiscover(false);
        }
      }
    },
  });

  // Bug-10643: auto-analysis profiles the added tables and opens the same
  // review step; nothing is created until the modeller confirms.
  const autoAnalyzeMutation = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("table", undefined);
      const contextKey = availability.contextKey;
      if (pendingAutoAnalyzeTables.length === 0) return null;
      const result = await modelTablesApi.profile(
        projectId, modelId, pendingAutoAnalyzeTables.map((t) => t.id),
      );
      availability.assertCurrent(contextKey);
      return result;
    },
    onSuccess: (profiled) => {
      setShowAutoAnalyzePrompt(false);
      if (!profiled) {
        setPendingAutoAnalyzeTables([]);
        setShowDiscover(false);
        return;
      }
      setReviewExistingTables(pendingAutoAnalyzeTables);
      setPendingAutoAnalyzeTables([]);
      setProfileResults(profiled);
      setClassifyStep(1);
    },
  });

  // Apply the reviewed roles to tables that were already added.
  const applyReviewedToExisting = useMutation({
    mutationFn: async () => {
      const contextKey = availability.contextKey;
      availability.assertCurrent(contextKey);
      availability.assertAvailable("dimension", undefined);
      if (!profileResults || !reviewExistingTables) return;
      for (const pt of profileResults) {
        const match = reviewExistingTables.find((tbl) => tbl.id === pt.model_table_id);
        if (!match) continue;
        const tblId = match.id;
        await createReviewedFields(tblId, pt.columns, (e: unknown) =>
          console.warn("Source panel operation failed:", e),
          contextKey,
        );
        if (pt.classification && pt.classification !== "unclassified") {
          availability.assertCurrent(contextKey);
          availability.assertAvailable("table", tblId);
          await modelTablesApi.update(projectId, modelId, sourceId, tblId, {
            table_type: pt.classification as "fact" | "dim_aggregate" | "dim_detail" | "unclassified",
          }).catch((e: unknown) => console.warn("Source panel operation failed:", e));
        }
      }
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      setReviewExistingTables(null);
      setProfileResults(null);
      setClassifyStep(0);
      setShowDiscover(false);
    },
  });

  function handleAddWithDuplicateCheck(action: "add" | "classify") {
    const names = Array.from(selected.values(), (row) => registeredPhysicalName(sourceType, row))
      .filter((name): name is string => name !== null);
    const dupes = findDuplicates(names);
    if (dupes.length > 0) {
      setDuplicateWarning({ duplicates: dupes, pendingAction: action });
    } else if (action === "add") {
      addTables.mutate();
    } else {
      profileMutation.mutate();
    }
  }

  function confirmDuplicateAdd() {
    if (!duplicateWarning) return;
    if (duplicateWarning.pendingAction === "add") {
      addTables.mutate();
    } else {
      profileMutation.mutate();
    }
    setDuplicateWarning(null);
  }

  const createAlias = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("table", undefined);
      if (!createAliasDialog) return;
      const t = createAliasDialog.table;
      const aliasTrim = newAlias.trim();
      const displayTrim = newAliasDisplayName.trim();
      await modelTablesApi.create(projectId, modelId, sourceId, {
        table_type: t.table_type as "fact" | "dim_aggregate" | "dim_detail" | "calendar",
        physical_name: t.physical_name,
        alias_of_table_id: t.alias_of_table_id ?? t.id,
        alias: aliasTrim || undefined,
        display_name: displayTrim || aliasTrim || t.display_name,
      });
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
      setCreateAliasDialog(null);
      setNewAlias("");
      setNewAliasDisplayName("");
    },
  });

  const deleteTable = useMutation({
    mutationFn: (tableId: string) => {
      availability.assertAvailable("table", tableId);
      return modelTablesApi.delete(projectId, modelId, sourceId, tableId);
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["joins", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
    },
  });

  const updateTableType = useMutation({
    mutationFn: ({ tableId, type }: { tableId: string; type: string }) => {
      availability.assertAvailable("table", tableId);
      return modelTablesApi.update(projectId, modelId, sourceId, tableId, {
        table_type: type as "fact" | "dim_aggregate" | "dim_detail" | "unclassified",
      });
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
    },
  });

  const confirmTbl = useConfirm();
  async function handleDeleteTable(tbl: { id: string; physical_name?: string; display_name?: string }) {
    const contextKey = availability.contextKey;
    const label = tbl.display_name || tbl.physical_name || "this table";
    const ok = await confirmTbl({
      mode: "typed-name",
      title: t("sources.deleteTableTitle"),
      message: (
        <span>
          {t("sources.deleteTableMessage", { name: label })}
        </span>
      ),
      confirmText: label,
      confirmLabel: t("sources.deleteTableLabel"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteTable.mutate(tbl.id); }
      catch (err) { useBuilderStore.getState().setGlobalMessage(err instanceof Error ? err.message : t("workingTarget.changed"), "info"); }
    }
  }

  // Re-classify existing tables: re-profile and update table_type
  const reclassify = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("table", undefined);
      const contextKey = availability.contextKey;
      // Calendar registration is an explicit modeller choice, not a profile classification.
      const existing = (tables.data ?? []).filter(
        (table) => table.table_type !== "calendar" && !table.calendar_table_id,
      );
      if (existing.length === 0) return;
      // The server profiles each registered table at the relation governed
      // queries read; results come back by table id, never by name.
      const profiled = await modelTablesApi.profile(
        projectId, modelId, existing.map((t: ModelTable) => t.id),
      );
      availability.assertCurrent(contextKey);
      // Update each table's type if the classification changed.
      // Per-table errors (e.g. 409 when a second fact is detected) are skipped
      // so one table's constraint does not abort the whole batch.
      for (const pt of profiled) {
        const match = existing.find((t: ModelTable) => t.id === pt.model_table_id);
        if (!match || match.table_type === pt.classification) continue;
        try {
          availability.assertCurrent(contextKey);
          availability.assertAvailable("table", match.id);
          await modelTablesApi.update(projectId, modelId, sourceId, match.id, {
            table_type: pt.classification as "fact" | "dim_aggregate" | "dim_detail" | "unclassified",
          });
        } catch {
          // Skip this table; do not abort the batch
        }
      }
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
    },
  });

  // Show all discovered tables — dimension tables can be added multiple
  // times with different aliases (dimension aliases). Truncation markers
  // are never selectable (F-014-05 / G-014-02).
  const discoverPayload = useMemo(
    () => normalizeDiscoverTablesResponse(discovery.data as DiscoverTablesResponse | DiscoveredTable[] | undefined),
    [discovery.data],
  );
  const availableTables = discoverPayload.tables;
  const catalogueTruncated = discoverPayload.truncated;

  return (
    <Box sx={{ mt: 0.5 }}>
      {/* Existing tables */}
      {tables.isLoading && <CircularProgress size={14} sx={{ ml: 1 }} />}
      {(tables.data ?? []).length > 0 && !stReadOnly && (
        <Box display="flex" alignItems="center" gap={0.5} sx={{ ml: 1, mb: 0.25 }}>
          <Button
            size="small"
            startIcon={<AutoFixHighIcon />}
            onClick={() => reclassify.mutate()}
            disabled={availability.scoped || reclassify.isPending}
          >
            {reclassify.isPending ? <CircularProgress size={14} /> : t("sources.autoReclassify")}
          </Button>
          {reclassify.isError && (
            <Typography variant="caption" color="error">{t("sources.reclassifyFailed")}</Typography>
          )}
          {reclassify.isSuccess && (
            <Typography variant="caption" color="success.main">{t("sources.reclassifySuccess")}</Typography>
          )}
        </Box>
      )}
      {(tables.data ?? []).length > 3 && (
        <Box sx={{ mx: 1, mb: 0.5 }}>
          <TextField
            size="small"
            fullWidth
            placeholder={t("sources.filterTablesPlaceholder")}
            value={tableSearch}
            onChange={(e) => setTableSearch(e.target.value)}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <SearchIcon fontSize="small" sx={{ color: "text.secondary" }} />
                </InputAdornment>
              ),
              endAdornment: tableSearch ? (
                <InputAdornment position="end">
                  <IconButton size="small" onClick={() => setTableSearch("")}>
                    <ClearIcon fontSize="small" />
                  </IconButton>
                </InputAdornment>
              ) : null,
            }}
            sx={{ "& .MuiInputBase-root": { height: 32 } }}
          />
          {deferredSearch && (
            <Typography variant="caption" color="text.secondary" sx={{ ml: 0.5 }}>
              {t("sources.showingFiltered", {
                filtered: String(filteredTables.length),
                total: String((tables.data ?? []).length),
              })}
            </Typography>
          )}
        </Box>
      )}
      {filteredTables.length > 0 && (
        <List dense disablePadding>
          {filteredTables.map((table: ModelTable) => (
            <ListItem
              key={table.id}
              aria-disabled={!availability.allows("table", table.id, true)}
              title={availability.reason("table", table.id)}
              ref={(el) => {
                rowRefs.current[table.id] = el;
              }}
              onClick={() => setEditDialog({ tableId: table.id, initialTab: "table-details" })}
              sx={{
                py: 0,
                opacity: availability.allows("table", table.id, true) ? 1 : 0.45,
                filter: availability.allows("table", table.id, true) ? undefined : "grayscale(1)",
                pl: 1,
                cursor: "pointer",
                transition: "background-color 1.2s ease-out",
                bgcolor: focusedTableId === table.id ? "primary.lighter" : "transparent",
                "&:hover": { bgcolor: focusedTableId === table.id ? "primary.lighter" : "action.hover" },
                ...(focusedTableId === table.id && {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  borderRadius: 1,
                }),
              }}
              secondaryAction={
                <Box display="flex" gap={0.25} alignItems="center">
                  {/* Bug-9896: the raw source preview is a modelling surface
                      (modeller+). Do not offer a button a viewer cannot use. */}
                  {canPreviewData && (
                    <Tooltip title={availability.scoped ? t("workingTarget.rawPreview") : t("sources.previewDataTooltip")}>
                      <IconButton
                        size="small"
                        disabled={availability.scoped}
                        onClick={(e) => {
                          e.stopPropagation();
                          if (!availability.scoped) setPreviewTable(table);
                        }}
                      >
                        <TableRowsIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  )}
                  <Tooltip title={t("sources.editTableTooltip")}>
                    <IconButton
                      size="small"
                      onClick={(e) => {
                        e.stopPropagation();
                        setEditDialog({ tableId: table.id, initialTab: "table-details" });
                      }}
                    >
                      <EditIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                  {!stReadOnly && table.table_type !== "fact" && (
                    <Tooltip title={t("sources.createAliasTooltip")}>
                      <IconButton
                        size="small"
                        onClick={(e) => {
                          e.stopPropagation();
                          if (availability.scoped) return;
                          setNewAlias("");
                          setNewAliasDisplayName("");
                          setCreateAliasDialog({ table: table });
                        }}
                      >
                        <CallSplitIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  )}
                  {!stReadOnly && (
                    <IconButton
                      size="small"
                      onClick={(e) => {
                        e.stopPropagation();
                        if (availability.allows("table", table.id)) handleDeleteTable(table);
                      }}
                    >
                      <DeleteIcon fontSize="small" />
                    </IconButton>
                  )}
                </Box>
              }
            >
              <TableChartIcon fontSize="small" sx={{ mr: 0.5, color: "text.secondary" }} />
              <ListItemText
                primary={
                  <Box component="span" display="flex" gap={0.5} alignItems="center">
                    <span>{table.display_name}</span>
                    {table.alias !== table.display_name && table.alias !== table.physical_name.split(".").pop() && (
                      <Typography variant="caption" component="span" fontWeight={600} sx={{ color: ui.green }}>
                        {t("sources.asAliasLabel", { alias: table.alias })}
                      </Typography>
                    )}
                  </Box>
                }
                secondary={
                  <Box component="span" display="flex" gap={0.5} alignItems="center">
                    <FormControl
                      size="small"
                      variant="standard"
                      onClick={(e) => e.stopPropagation()}
                      sx={{ minWidth: 90 }}
                    >
                      <Select inputProps={{ "aria-label": t("sources.tableTypeFor", { table: table.display_name }) }}
                        value={table.table_type}
                        disableUnderline
                        disabled={stReadOnly || table.table_type === "calendar" || !availability.allows("table", table.id)}
                        onChange={(e) => {
                          e.stopPropagation();
                          updateTableType.mutate({ tableId: table.id, type: e.target.value });
                        }}
                        sx={{ fontSize: 10, height: 18, "& .MuiSelect-select": { py: 0, pl: 0 } }}
                      >
                        {table.table_type === "calendar" && (
                          <MenuItem value="calendar" sx={{ fontSize: 12 }}>{tableTypeLabel("calendar", t)}</MenuItem>
                        )}
                        {table.table_type === "unclassified" && (
                          <MenuItem value="unclassified" sx={{ fontSize: 12 }}>{tableTypeLabel("unclassified", t)}</MenuItem>
                        )}
                        <MenuItem value="fact" sx={{ fontSize: 12 }}>{tableTypeLabel("fact", t)}</MenuItem>
                        <MenuItem value="dim_aggregate" sx={{ fontSize: 12 }}>{tableTypeLabel("dim_aggregate", t)}</MenuItem>
                        <MenuItem value="dim_detail" sx={{ fontSize: 12 }}>{tableTypeLabel("dim_detail", t)}</MenuItem>
                      </Select>
                    </FormControl>
                    <span>·</span>
                    <span>{table.alias}</span>
                    {table.alias !== table.physical_name.split(".").pop() && (
                      <span style={{ opacity: 0.6 }}>({table.physical_name})</span>
                    )}
                  </Box>
                }
                primaryTypographyProps={{ variant: "body2", component: "div" }}
                secondaryTypographyProps={{ variant: "caption", component: "div" }}
              />
            </ListItem>
          ))}
        </List>
      )}

      {/* Discover button */}
      {!showDiscover && !stReadOnly ? (
        <Button size="small" startIcon={<AddIcon />} onClick={triggerDiscover} sx={{ ml: 1, mt: 0.5 }}>
          {t("sources.addTablesButton")}
        </Button>
      ) : !showDiscover ? null : (
        <Box sx={{ px: 1, py: 1, bgcolor: ui.mutedBg, borderRadius: 1, mt: 0.5 }}>
          {/* Step indicator for classify flow */}
          {classifyStep === 1 && profileResults ? (
            /* Classification review */
            <Box>
              <Typography variant="subtitle2" fontWeight={700} mb={1}>
                {t("sources.classifyResultsTitle")}
              </Typography>
              <Typography variant="caption" color="text.secondary" mb={1} display="block">
                {t("sources.classifyResultsDesc")}
              </Typography>
              {profileResults.map((pt) => (
                <Card key={profiledTableKey(pt)} variant="outlined" sx={{ mb: 1 }}>
                  <CardContent sx={{ py: 1, "&:last-child": { pb: 1 } }}>
                    <Box display="flex" alignItems="center" gap={1} mb={0.5}>
                      <TableChartIcon fontSize="small" />
                      <Typography variant="body2" fontWeight={600}>
                        {pt.table}
                      </Typography>
                      <FormControl size="small" sx={{ minWidth: 130 }}>
                        <Select inputProps={{ "aria-label": t("sources.classificationFor", { table: pt.table }) }}
                          value={pt.classification}
                          onChange={(e) => {
                            const next = e.target.value as ProfiledTable["classification"];
                            setProfileResults((prev) =>
                              prev
                                ? prev.map((p) =>
                                    profiledTableKey(p) === profiledTableKey(pt)
                                      ? { ...p, classification: next }
                                      : p,
                                  )
                                : prev,
                            );
                          }}
                          sx={{ height: 24, fontSize: 12 }}
                        >
                          <MenuItem value="fact">{t("tableType.fact")}</MenuItem>
                          <MenuItem value="dim_aggregate">{t("tableType.dimAggregate")}</MenuItem>
                          <MenuItem value="dim_detail">{t("tableType.dimDetail")}</MenuItem>
                          {/* Bug-11595: no Calendar here; the create API registers a
                              calendar only through Generate or Bind existing. */}
                        </Select>
                      </FormControl>
                      <Typography variant="caption" color="text.secondary" sx={{ ml: "auto" }}>
                        {formatProfileCount(pt.row_count, pt.row_count_str) ?? "?"}{" "}{t("sources.rows")}
                      </Typography>
                    </Box>
                    <Typography variant="caption" color="text.secondary">
                      {pt.schema} --{" "}
                      {pt.columns.filter((c) => c.suggested_role === "measure").length}{" "}{t("sources.measures")},{" "}
                      {pt.columns.filter((c) => c.suggested_role === "dimension").length}{" "}{t("sources.dimensions")},{" "}
                      {pt.columns.filter((c) => c.suggested_role === "time_dimension").length}{" "}{t("sources.timeDims")}
                    </Typography>
                    {pt.cardinality_available === false && (
                      <Alert severity="info" sx={{ mt: 0.5, py: 0, fontSize: 12 }}>
                        {t("sources.cardinalityUnavailable")}
                      </Alert>
                    )}
                    <Box sx={{ mt: 0.5, maxHeight: 180, overflow: "auto" }}>
                      {/* Column header */}
                      <Box
                        display="flex"
                        alignItems="center"
                        gap={0.5}
                        sx={{ py: 0.25, borderBottom: 1, borderColor: "divider", mb: 0.25 }}
                      >
                        <Typography variant="caption" fontWeight={700} sx={{ minWidth: 130 }}>
                          {t("sources.columnHeader")}
                        </Typography>
                        <Typography variant="caption" fontWeight={700} sx={{ minWidth: 80 }}>
                          {t("sources.typeColumnHeader")}
                        </Typography>
                        <Typography variant="caption" fontWeight={700} sx={{ minWidth: 90 }}>
                          {t("sources.roleColumnHeader")}
                        </Typography>
                        <Typography variant="caption" fontWeight={700} sx={{ minWidth: 70 }}>
                          {t("sources.aggColumnHeader")}
                        </Typography>
                        <Typography variant="caption" fontWeight={700} sx={{ minWidth: 50 }}>
                          {t("sources.distinctColumnHeader")}
                        </Typography>
                      </Box>
                      {pt.columns.map((col) => (
                        <Box
                          key={col.column_name}
                          display="flex"
                          alignItems="center"
                          gap={0.5}
                          sx={{ py: 0.15 }}
                        >
                          <Typography variant="caption" sx={{ minWidth: 130 }} noWrap>
                            {col.column_name}
                          </Typography>
                          <Typography variant="caption" color="text.secondary" sx={{ minWidth: 80 }} noWrap>
                            {col.data_type}
                          </Typography>
                          <Select
                            size="small"
                            value={col.suggested_role}
                            aria-label={t("sources.roleColumnHeader")}
                            onChange={(e) => {
                              const role = e.target.value as ProfiledTable["columns"][number]["suggested_role"];
                              updateReviewedColumn(profiledTableKey(pt), col.column_name, {
                                suggested_role: role,
                                suggested_agg: role === "measure" ? (col.suggested_agg ?? "sum") : null,
                              });
                            }}
                            sx={{
                              height: 22, fontSize: 10, minWidth: 90,
                              bgcolor: col.suggested_role === "measure" ? ui.goldBg : col.suggested_role === "time_dimension" ? ui.greenBg : ui.mutedBg,
                            }}
                          >
                            {PROFILE_ROLES.map((r) => (
                              <MenuItem key={r} value={r} sx={{ fontSize: 12 }}>{t(`sources.role.${r}`)}</MenuItem>
                            ))}
                          </Select>
                          <Box sx={{ minWidth: 70 }}>
                            {col.suggested_role === "measure" ? (
                              <Select
                                size="small"
                                value={col.suggested_agg ?? "sum"}
                                aria-label={t("sources.aggColumnHeader")}
                                onChange={(e) =>
                                  updateReviewedColumn(profiledTableKey(pt), col.column_name, {
                                    suggested_agg: e.target.value as ProfileAgg,
                                  })
                                }
                                sx={{ height: 22, fontSize: 10, minWidth: 70 }}
                              >
                                {PROFILE_AGGS.map((a) => (
                                  <MenuItem key={a} value={a} sx={{ fontSize: 12 }}>{t(`sources.agg.${a}`)}</MenuItem>
                                ))}
                              </Select>
                            ) : null}
                          </Box>
                          <Typography variant="caption" color="text.secondary" sx={{ minWidth: 50 }}>
                            {col.approx_distinct != null
                              ? `${formatProfileCount(col.approx_distinct, col.approx_distinct_str)}${
                                  col.cardinality_ratio != null
                                    ? ` (${(col.cardinality_ratio * 100).toFixed(1)}%)`
                                    : ""
                                }`
                              : col.cardinality_skip_reason ?? "--"}
                          </Typography>
                        </Box>
                      ))}
                    </Box>
                  </CardContent>
                </Card>
              ))}
              <Box display="flex" gap={1}>
                <Button
                  size="small"
                  variant="contained"
                  startIcon={<CheckCircleIcon />}
                  onClick={() => (reviewExistingTables ? applyReviewedToExisting.mutate() : addClassified.mutate())}
                  disabled={availability.scoped || addClassified.isPending || applyReviewedToExisting.isPending}
                >
                  {addClassified.isPending || applyReviewedToExisting.isPending ? (
                    <CircularProgress size={16} />
                  ) : (
                    t("sources.confirmAndAdd")
                  )}
                </Button>
                <Button size="small" onClick={() => { setClassifyStep(0); setProfileResults(null); setReviewExistingTables(null); }}>
                  {t("common.back")}
                </Button>
                <Button size="small" onClick={() => { setShowDiscover(false); setReviewExistingTables(null); }}>
                  {t("common.cancel")}
                </Button>
              </Box>
              {addClassified.isError && (
                <Alert severity="error" sx={{ mt: 0.5 }}>
                  {(() => {
                    const err = addClassified.error as
                      | { response?: { data?: { detail?: unknown } }; message?: string }
                      | undefined;
                    const detail = err?.response?.data?.detail;
                    if (typeof detail === "string" && detail) return detail;
                    if (err?.message) return err.message;
                    return t("sources.classifyFailed");
                  })()}
                </Alert>
              )}
            </Box>
          ) : (
            /* Table selection step */
            <Box>
              <Box display="flex" flexWrap="wrap" gap={1} alignItems="center" mb={1}>
                <TextField
                  label={t("sources.schemaFilterLabel")}
                  size="small"
                  value={schemaFilter}
                  onChange={(e) => setSchemaFilter(e.target.value)}
                  placeholder={sourceType === "bigquery" ? "my_dataset" : "public"}
                  sx={{ flex: "1 1 140px" }}
                />
                <TextField
                  label={t("sources.tableFilterLabel")}
                  size="small"
                  value={tableFilter}
                  onChange={(e) => setTableFilter(e.target.value)}
                  sx={{ flex: "1 1 140px" }}
                />
                <Button
                  size="small"
                  variant="outlined"
                  onClick={runDiscovery}
                  disabled={discovery.isFetching}
                >
                  {discovery.isFetching ? <CircularProgress size={16} /> : t("sources.scanButton")}
                </Button>
              </Box>

              {discovery.isError && (
                <Alert severity="error" sx={{ mb: 1 }}>
                  {(() => {
                    const err = discovery.error as
                      | { response?: { data?: { detail?: unknown } }; message?: string }
                      | undefined;
                    const detail = err?.response?.data?.detail;
                    if (typeof detail === "string" && detail) return detail;
                    if (err?.message) return err.message;
                    return t("sources.discoverError");
                  })()}
                </Alert>
              )}
              {catalogueTruncated && (
                <Alert severity="warning" sx={{ mb: 1 }}>
                  {t("sources.catalogueTruncated")}
                </Alert>
              )}
              {discovery.isSuccess && availableTables.length === 0 && (
                <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                  {t("sources.noNewTablesFound")}
                </Typography>
              )}
              {availableTables.length > 0 && (
                <>
                  <Box display="flex" alignItems="center" gap={1}>
                    <Typography variant="caption" color="text.secondary">
                      {t("sources.tablesFound", { count: availableTables.length })}
                      {selected.size > 0 && ` — ${t("sources.tablesSelected", { count: selected.size })}`}
                    </Typography>
                    <FormControlLabel
                      sx={{ ml: "auto", mr: 0 }}
                      control={
                        <Checkbox
                          size="small"
                          checked={availableTables.length > 0 && selected.size === availableTables.length}
                          indeterminate={selected.size > 0 && selected.size < availableTables.length}
                          onChange={() => {
                            discoveryGeneration.current += 1;
                            if (selected.size === availableTables.length) {
                              setSelected(new Map());
                            } else {
                              setSelected(new Map(availableTables.map((d) => [discoveryKey(d), d])));
                            }
                          }}
                        />
                      }
                      label={<Typography variant="caption">{t("sources.selectAll")}</Typography>}
                    />
                  </Box>
                  <Box
                    sx={{
                      maxHeight: 240,
                      overflow: "auto",
                      border: 1,
                      borderColor: "divider",
                      borderRadius: 1,
                      mt: 0.5,
                      mb: 1,
                    }}
                  >
                    {availableTables.map((d: DiscoveredTable) => {
                      const key = discoveryKey(d);
                      return (
                        <FormControlLabel
                          key={key}
                          sx={{ display: "flex", mx: 0, px: 1, py: 0, "&:hover": { bgcolor: "action.hover" } }}
                          control={
                            <Checkbox size="small" checked={selected.has(key)} onChange={() => toggleTable(d)} />
                          }
                          label={
                            <Box>
                              <Typography variant="body2">{d.table}</Typography>
                              <Typography variant="caption" color="text.secondary">
                                {d.schema} -- {d.type}
                              </Typography>
                            </Box>
                          }
                        />
                      );
                    })}
                  </Box>
                </>
              )}
              <Box display="flex" gap={1}>
                <Button
                  size="small"
                  variant="contained"
                  startIcon={<AutoFixHighIcon />}
                  onClick={() => handleAddWithDuplicateCheck("classify")}
                  disabled={availability.scoped || selected.size === 0 || profileMutation.isPending}
                  sx={{ bgcolor: ui.purple, "&:hover": { bgcolor: ui.purple, filter: "brightness(1.15)" } }}
                >
                    {profileMutation.isPending ? (
                      <CircularProgress size={16} />
                    ) : (
                      t("sources.autoClassifyButton", { count: selected.size })
                    )}
                </Button>
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => handleAddWithDuplicateCheck("add")}
                  disabled={availability.scoped || selected.size === 0 || addTables.isPending}
                >
                  {addTables.isPending ? <CircularProgress size={16} /> : t("sources.addWithoutClassify")}
                </Button>
                <Button size="small" onClick={() => setShowDiscover(false)}>
                  {t("common.cancel")}
                </Button>
              </Box>
              {profileMutation.isError && (
                <Alert severity="error" sx={{ mt: 0.5 }}>
                  {t("sources.profileFailed")}
                </Alert>
              )}
              {addTables.isError && (
                <Alert severity="error" sx={{ mt: 0.5 }}>
                  {(addTables.error as any)?.message ?? t("sources.addFailed")}
                </Alert>
              )}
              {addTablesWarnings.length > 0 && (
                <Alert severity="error" sx={{ mt: 0.5 }}>
                  {t("sources.columnDiscoveryFailed", { tables: addTablesWarnings.join(", ") })}
                </Alert>
              )}
            </Box>
          )}
        </Box>
      )}

      {editDialog && editingTable && (
        <TableEditDialog
          open
          onClose={() => setEditDialog(null)}
          projectId={projectId}
          modelId={modelId}
          sourceId={sourceId}
          table={editingTable}
          connectionId={connectionId}
          initialTab={editDialog.initialTab}
        />
      )}

      {previewTable && !availability.scoped && (
        <DataPreviewPanel
          open={!!previewTable}
          onClose={() => setPreviewTable(null)}
          projectId={projectId}
          modelId={modelId}
          tableId={previewTable.id}
          tableName={previewTable.display_name || previewTable.alias}
          contextKey={availability.contextKey}
          beforeQuery={() => {
            availability.assertCurrent(availability.contextKey);
            if (availability.scoped) throw new Error(t("workingTarget.rawPreview"));
          }}
        />
      )}

      <Dialog
        open={!!createAliasDialog}
        onClose={() => setCreateAliasDialog(null)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>{t("sources.createAliasDialogTitle")}</DialogTitle>
        <DialogContent>
          {createAliasDialog && (
            <Stack spacing={1.5} sx={{ mt: 1 }}>
              <Typography variant="caption" color="text.secondary">
                {t("sources.createAliasDescription", { physicalName: createAliasDialog.table.physical_name })}{" "}
                <Link
                  href="/help/modelling/dimension-aliases.html"
                  target="_blank"
                  rel="noopener"
                >
                  {t("sources.learnMore")}
                </Link>
              </Typography>
              <TextField
                label={t("sources.aliasLabel")}
                size="small"
                fullWidth
                value={newAlias}
                onChange={(e) => setNewAlias(e.target.value)}
                helperText={t("sources.aliasHelperText")}
                autoFocus
              />
              <TextField
                label={t("sources.aliasDisplayNameLabel")}
                size="small"
                fullWidth
                value={newAliasDisplayName}
                onChange={(e) => setNewAliasDisplayName(e.target.value)}
                helperText={t("sources.aliasDisplayNameHelperText")}
              />
              {createAlias.isError && (
                <Alert severity="error">
                  {(createAlias.error as any)?.response?.data?.detail ??
                    t("sources.createAliasFailed")}
                </Alert>
              )}
            </Stack>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setCreateAliasDialog(null)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => createAlias.mutate()}
            disabled={availability.scoped || !newAlias.trim() || createAlias.isPending}
          >
            {createAlias.isPending ? <CircularProgress size={16} /> : t("common.create")}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Duplicate table warning dialog (Bug-388) */}
      <Dialog
        open={!!duplicateWarning}
        onClose={() => setDuplicateWarning(null)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>{t("sources.duplicatesDetectedTitle")}</DialogTitle>
        <DialogContent>
          <Typography variant="body2" sx={{ mb: 1 }}>
            {t("sources.duplicatesDetectedMessage")}
          </Typography>
          <List dense>
            {duplicateWarning?.duplicates.map((d) => (
              <ListItem key={d.physicalName} disablePadding>
                <ListItemText
                  primary={d.physicalName}
                  secondary={t("sources.existingAlias", { alias: d.existingAlias })}
                  primaryTypographyProps={{ variant: "body2" }}
                  secondaryTypographyProps={{ variant: "caption" }}
                />
              </ListItem>
            ))}
          </List>
          <Typography variant="body2">
            {t("sources.continueAsAliases")}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDuplicateWarning(null)}>{t("common.cancel")}</Button>
          <Button variant="contained" onClick={confirmDuplicateAdd}>
            {t("sources.addAsAliases")}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Auto-analyze prompt after Add Without Classify (Bug-389) */}
      <Dialog
        open={showAutoAnalyzePrompt}
        onClose={() => { setShowAutoAnalyzePrompt(false); setPendingAutoAnalyzeTables([]); setShowDiscover(false); }}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>{t("sources.autoAnalyzeTitle")}</DialogTitle>
        <DialogContent>
          <Typography variant="body2">
            {t("sources.autoAnalyzeMessage", { count: pendingAutoAnalyzeTables.length })}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => { setShowAutoAnalyzePrompt(false); setPendingAutoAnalyzeTables([]); setShowDiscover(false); }}>
            {t("common.no")}
          </Button>
          <Button
            variant="contained"
            onClick={() => autoAnalyzeMutation.mutate()}
            disabled={availability.scoped || autoAnalyzeMutation.isPending}
          >
            {autoAnalyzeMutation.isPending ? <CircularProgress size={16} /> : t("sources.yesAnalyze")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

/* ------------------------------------------------------------------ */
/* Main SourcesPanel                                                  */
/* ------------------------------------------------------------------ */
export default function SourcesPanel() {
  const t = useT();
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingSourceId, setEditingSourceId] = useState<string | null>(null);
  const [stName, setStName] = useState("");
  const [stType, setStType] = useState("postgresql");
  const [stConnId, setStConnId] = useState("");
  const [stSchema, setStSchema] = useState(defaultSchemaValue("postgresql"));
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [expandedInit, setExpandedInit] = useState(false);
  const [autoDiscoverIds, setAutoDiscoverIds] = useState<Set<string>>(new Set());
  const [calendarSourceId, setCalendarSourceId] = useState<string | null>(null);
  const [statsSourceId, setStatsSourceId] = useState<string | null>(null);
  const [aliasMapOpen, setAliasMapOpen] = useState(false);
  const [confirmingRepoint, setConfirmingRepoint] = useState(false);
  const editSessionGeneration = useRef(0);
  const activeEditSession = useRef(0);

  const sources = useSources(projectId!, modelId!);
  const connections = useConnections(projectId!);
  const focusedSourceId = useBuilderStore((s) => s.focusedSourceId);
  // Bug-5301: gate mutating controls when the model is opened read-only.
  const readOnly = useBuilderStore((s) => s.readOnly);

  useEffect(() => {
    if (expandedInit || !sources.data) return;
    const init: Record<string, boolean> = {};
    for (const s of sources.data) init[s.id] = true;
    setExpanded(init);
    setExpandedInit(true);
  }, [sources.data, expandedInit]);

  useEffect(() => {
    if (!focusedSourceId) return;
    setExpanded((prev) =>
      prev[focusedSourceId] ? prev : { ...prev, [focusedSourceId]: true },
    );
  }, [focusedSourceId]);

  const confirm = useConfirm();

  type CreateSourceRequest = {
    projectId: string;
    modelId: string;
    generation: number;
    payload: SourceCreate;
  };

  function createSourceRequest(): CreateSourceRequest {
    return {
      projectId: projectId!,
      modelId: modelId!,
      generation: activeEditSession.current,
      payload: {
        project_connection_id: stConnId,
        display_name: stName,
        default_schema: stSchema || undefined,
        config: { schema: stSchema },
      },
    };
  }

  // A saved change refreshes the sources of the model it was saved to, even
  // when the editor has since closed or the panel shows another model. Only
  // the dialog state belongs to the editing session that submitted it.
  function reconcileSources(request: { projectId: string; modelId: string }) {
    qc.invalidateQueries({ queryKey: ["sources", request.projectId, request.modelId] });
  }

  const createSource = useMutation({
    mutationFn: (request: CreateSourceRequest) =>
      sourcesApi.create(request.projectId, request.modelId, request.payload),
    onSuccess: (newSource, request) => {
      reconcileSources(request);
      setExpanded((prev) => ({ ...prev, [newSource.id]: true }));
      setAutoDiscoverIds((prev) => new Set(prev).add(newSource.id));
      if (activeEditSession.current === request.generation) setDialogOpen(false);
    },
  });

  type UpdateSourceRequest = {
    projectId: string;
    modelId: string;
    sourceId: string;
    generation: number;
    payload: SourceUpdate;
  };

  function sourceUpdatePayload(): SourceUpdate {
    return {
      display_name: stName,
      project_connection_id: stConnId,
      default_schema: stSchema || undefined,
      config: { schema: stSchema },
    };
  }

  function updateSourceRequest(): UpdateSourceRequest {
    // Capture the complete request before React Query can pause or retry it.
    // A confirmation retry must submit this exact operation, never whatever the
    // editor fields happen to hold when the refusal arrives.
    return {
      projectId: projectId!,
      modelId: modelId!,
      sourceId: editingSourceId!,
      generation: activeEditSession.current,
      payload: sourceUpdatePayload(),
    };
  }

  const updateSource = useMutation({
    mutationFn: (request: UpdateSourceRequest) =>
      sourcesApi.update(
        request.projectId, request.modelId, request.sourceId, request.payload,
      ),
    onSuccess: async (_result, request) => {
      const previous = qc.getQueryData<{ id: string; project_connection_id: string }[]>(
        ["sources", request.projectId, request.modelId],
      )?.find((s) => s.id === request.sourceId);
      if (previous?.project_connection_id !== request.payload.project_connection_id) {
        // Connector changes can change the types and time roles of existing columns.
        await invalidateModelScopedCaches(qc, request.projectId, request.modelId);
      } else {
        reconcileSources(request);
      }
      if (activeEditSession.current !== request.generation) return;
      setConfirmingRepoint(false);
      setDialogOpen(false);
      setEditingSourceId(null);
    },
    onError: async (error, request) => {
      // Re-pointing a source that deployed models read changes their live
      // reports at once: list them and save again only when confirmed.
      const detail = repointConfirmation(error);
      if (!detail || activeEditSession.current !== request.generation) return;
      setConfirmingRepoint(true);
      try {
        const ok = await confirm({
          title: t("sources.repointConfirmTitle"),
          message: t("sources.repointConfirmMessage"),
          consequences: (
            <List dense disablePadding>
              {detail.deployed_models.map((m) => (
                <ListItem key={m.model_id} disableGutters>
                  <ListItemText
                    primary={m.display_name}
                    secondary={
                      m.reports.length
                        ? m.reports.map((r) => `${r.asset_name} (${r.asset_type})`).join(", ")
                        : t("sources.repointNoReports")
                    }
                  />
                </ListItem>
              ))}
            </List>
          ),
          confirmLabel: t("sources.repointConfirmLabel"),
        });
        if (!ok) {
          updateSource.reset();
          return;
        }
        if (activeEditSession.current !== request.generation) return;
        updateSource.mutate({
          ...request,
          payload: {
            ...request.payload,
            confirm_repoint: true,
            confirm_repoint_token: detail.confirmation_token,
          },
        });
      } finally {
        if (activeEditSession.current === request.generation) {
          setConfirmingRepoint(false);
        }
      }
    },
  });

  const deleteSource = useMutation({
    mutationFn: (request: { projectId: string; modelId: string; sourceId: string }) =>
      sourcesApi.delete(request.projectId, request.modelId, request.sourceId),
    onSuccess: (_result, request) => reconcileSources(request),
  });

  async function handleDeleteSource(s: { id: string; display_name?: string }) {
    const label = s.display_name || t("sources.thisSource");
    const ok = await confirm({
      mode: "typed-name",
      title: t("sources.deleteSourceTitle"),
      message: (
        <span>
          {t("sources.deleteSourceMessage", { name: label })}
        </span>
      ),
      confirmText: label,
      confirmLabel: t("sources.deleteSourceLabel"),
    });
    if (ok) deleteSource.mutate({ projectId: projectId!, modelId: modelId!, sourceId: s.id });
  }

  function invalidateEditSession() {
    activeEditSession.current = ++editSessionGeneration.current;
    setConfirmingRepoint(false);
  }

  function closeSourceDialog() {
    activeEditSession.current = ++editSessionGeneration.current;
    setConfirmingRepoint(false);
    setDialogOpen(false);
    setEditingSourceId(null);
  }

  function openDialog() {
    invalidateEditSession();
    createSource.reset();
    updateSource.reset();
    setEditingSourceId(null);
    setStName("");
    setStType("postgresql");
    setStConnId("");
    setStSchema(defaultSchemaValue("postgresql"));
    setDialogOpen(true);
  }

  function openEditSourceDialog(sourceId: string) {
    const src = sources.data?.find((s) => s.id === sourceId);
    if (!src) return;
    invalidateEditSession();
    updateSource.reset();
    setEditingSourceId(sourceId);
    setStName(src.display_name);
    setStType(src.source_type);
    setStConnId(src.project_connection_id);
    setStSchema(getSourceSchema(src.config as Record<string, unknown> | undefined) ?? defaultSchemaValue(src.source_type));
    setDialogOpen(true);
  }

  // The connector type follows the chosen connection; it is not chosen here.
  function handleTypeChange(nextType: string) {
    const prevDefault = defaultSchemaValue(stType);
    const nextDefault = defaultSchemaValue(nextType);
    setStType(nextType);
    if (!stSchema || stSchema === prevDefault) {
      setStSchema(nextDefault);
    }
  }

  function handleConnChange(connId: string) {
    setStConnId(connId);
    const conn = connections.data?.find((c: Connection) => c.id === connId);
    if (conn) {
      // Phase C legacy fallback: the historical ``jdbc`` value collapses
      // to the canonical ``hadoop_spark`` so source forms display the
      // right options. New connections are already ``hadoop_spark``.
      const mapped =
        conn.connection_type === "jdbc" ? "hadoop_spark" : conn.connection_type;
      handleTypeChange(mapped);
    }
  }

  function toggleExpand(id: string) {
    setExpanded((prev) => ({ ...prev, [id]: !prev[id] }));
  }

  return (
    <Box>
      {/* Target section — above sources */}
      <Box mb={2}>
        <Typography variant="subtitle2" fontWeight={700} mb={1}>
          {t("sources.targetSectionTitle")}
        </Typography>
        <TargetPanel />
      </Box>

      <Divider sx={{ mb: 2 }} />

      {/* Sources header */}
      <Box display="flex" mb={1.5} gap={1}>
        <Typography variant="subtitle2" fontWeight={700} flexGrow={1}>
          {t("sources.sourcesSectionTitle")}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          onClick={() => setAliasMapOpen(true)}
        >
          {t("sources.aliasMapButton")}
        </Button>
        {!readOnly && (
          <Button
            size="small"
            variant="contained"
            startIcon={<AddIcon />}
            onClick={openDialog}
          >
            {t("sources.addSourceButton")}
          </Button>
        )}
      </Box>

      {sources.isLoading ? (
        <CircularProgress size={20} />
      ) : (
        <Stack spacing={1}>
          {sources.data?.map((s) => {
            const savedSchema = getSourceSchema(s.config as Record<string, unknown> | undefined);
            return (
            <Card key={s.id} variant="outlined">
              <CardContent sx={{ py: 1, "&:last-child": { pb: 1 } }}>
                <Box display="flex" alignItems="center" gap={1}>
                  <IconButton size="small" onClick={() => toggleExpand(s.id)}>
                    {expanded[s.id] ? (
                      <ExpandLessIcon fontSize="small" />
                    ) : (
                      <ExpandMoreIcon fontSize="small" />
                    )}
                  </IconButton>
                  <Box flexGrow={1}>
                    <Typography variant="body2" fontWeight={600}>
                      {s.display_name}
                    </Typography>
                    <Typography variant="caption" color="text.secondary" display="block" mt={0.25}>
                      {s.source_type}{savedSchema ? ` · ${savedSchema}` : ""}
                    </Typography>
                  </Box>
                  {!readOnly && <Tooltip title={t("sources.statsTooltip")}>
                    <IconButton
                      size="small"
                      onClick={() => setStatsSourceId(s.id)}
                      data-testid={`source-stats-btn-${s.id}`}
                    >
                      <BarChartIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>}
                  <Tooltip title={t("sources.calendarTooltip")}>
                    <IconButton
                      size="small"
                      onClick={() => setCalendarSourceId(s.id)}
                    >
                      <CalendarMonthIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                  {!readOnly && (
                    <Tooltip title={t("sources.editSourceTooltip")}>
                      <IconButton size="small" onClick={() => openEditSourceDialog(s.id)}>
                        <EditIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  )}
                  {!readOnly && (
                    <Tooltip title={t("sources.deleteSourceTooltip")}>
                      <IconButton size="small" onClick={() => handleDeleteSource(s)}>
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  )}
                </Box>
                <Collapse in={expanded[s.id]} unmountOnExit>
                  <Divider sx={{ my: 0.5 }} />
                  <Typography variant="caption" color="text.secondary" sx={{ ml: 1 }}>
                    {t("sources.tablesLabel")}
                  </Typography>
                  <SourceTables
                    projectId={projectId!}
                    modelId={modelId!}
                    sourceId={s.id}
                    sourceType={s.source_type}
                    connectionId={s.project_connection_id}
                    initialSchema={savedSchema ?? defaultSchemaValue(s.source_type)}
                    autoDiscover={autoDiscoverIds.has(s.id)}
                  />
                </Collapse>
              </CardContent>
            </Card>
            );
          })}
          {sources.data?.length === 0 && (
            <Typography variant="body2" color="text.secondary">
              {t("sources.noSourcesMessage")}
            </Typography>
          )}
        </Stack>
      )}

      {/* Target section moved to top */}

      {/* Create / Edit Source Dialog */}
      <Dialog
        open={dialogOpen}
        onClose={() => { if (!confirmingRepoint) closeSourceDialog(); }}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>{editingSourceId ? t("sources.editSourceDialogTitle") : t("sources.addSourceDialogTitle")}</DialogTitle>
        <DialogContent>
          <TextField
            label={t("sources.displayNameLabel")}
            fullWidth
            margin="normal"
            value={stName}
            onChange={(e) => setStName(e.target.value)}
            disabled={confirmingRepoint}
            autoFocus
          />
          <FormControl fullWidth margin="normal">
            <InputLabel>{t("sources.connectionLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("sources.connectionLabel") }}
              value={stConnId}
              label={t("sources.connectionLabel")}
              disabled={confirmingRepoint}
              onChange={(e) => handleConnChange(e.target.value)}
            >
              {connections.data?.map((c) => (
                <MenuItem key={c.id} value={c.id}>
                  {c.display_name} ({c.connection_type})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          {(connections.data?.length ?? 0) === 0 && (
            <Typography variant="body2" color="warning.main" mt={1}>
              {t("sources.noConnectionsWarning")}
            </Typography>
          )}
          <TextField
            label={`${stType === "bigquery" ? t("sources.datasetLabel") : t("sources.schemaLabel")} *`}
            name="source-schema"
            fullWidth
            margin="normal"
            value={stSchema}
            onChange={(e) => setStSchema(e.target.value)}
            disabled={confirmingRepoint}
            placeholder={stType === "bigquery" ? t("sources.schemaPlaceholder") : defaultSchemaValue(stType)}
            autoComplete="new-password"
          />
          <Typography variant="body2" color="text.secondary" mt={1}>
            {t("sources.afterCreatingTip")}
          </Typography>
          {(createSource.isError || (updateSource.isError && !repointConfirmation(updateSource.error))) && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {editingSourceId ? t("sources.updateFailed") : t("sources.createFailed")}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={closeSourceDialog} disabled={confirmingRepoint}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => editingSourceId ? updateSource.mutate(updateSourceRequest()) : createSource.mutate(createSourceRequest())}
            disabled={!stName || !stConnId || !stSchema || createSource.isPending || updateSource.isPending || confirmingRepoint}
          >
            {(createSource.isPending || updateSource.isPending)
              ? <CircularProgress size={18} />
              : editingSourceId ? t("common.save") : t("common.create")}
          </Button>
        </DialogActions>
      </Dialog>

      {calendarSourceId && (
        <CalendarTableDialog
          open={!!calendarSourceId}
          onClose={() => setCalendarSourceId(null)}
          projectId={projectId!}
          modelId={modelId!}
          sourceId={calendarSourceId}
          dialect={
            sources.data?.find((s) => s.id === calendarSourceId)?.source_type ?? "postgresql"
          }
        />
      )}

      <AliasMapDialog
        open={aliasMapOpen}
        onClose={() => setAliasMapOpen(false)}
        projectId={projectId!}
        modelId={modelId!}
      />

      <Dialog
        open={!!statsSourceId}
        onClose={() => setStatsSourceId(null)}
        maxWidth="lg"
        fullWidth
      >
        <DialogTitle>
          <Box display="flex" alignItems="center">
            <Typography variant="h6" flexGrow={1}>
              {t("sources.sourceStatisticsTitle")}
            </Typography>
            <IconButton onClick={() => setStatsSourceId(null)} size="small">
              <ClearIcon fontSize="small" />
            </IconButton>
          </Box>
        </DialogTitle>
        <DialogContent>
          {!readOnly && statsSourceId && <StatisticsPanel initialSourceId={statsSourceId} />}
        </DialogContent>
      </Dialog>
    </Box>
  );
}
