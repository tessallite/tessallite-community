import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useT } from "../../i18n";
import { formatDate, formatDateTime } from "../../i18n/dates";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  List,
  ListItem,
  ListItemText,
  MenuItem,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import HistoryIcon from "@mui/icons-material/History";
import RefreshIcon from "@mui/icons-material/Refresh";
import RestoreIcon from "@mui/icons-material/Restore";
import PreviewIcon from "@mui/icons-material/Visibility";
import VerifiedIcon from "@mui/icons-material/Verified";
import BlockIcon from "@mui/icons-material/Block";
import StarIcon from "@mui/icons-material/Star";
import StarBorderIcon from "@mui/icons-material/StarBorder";
import AccessTimeIcon from "@mui/icons-material/AccessTime";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";

import { namedSetsApi, namedQueriesApi, dimensionsApi, preferencesApi, queryRouterApiClient } from "../../api/client";
import { extractApiError } from "../../utils/extractApiError";
import { rowSecurityDeniedAll } from "../../utils/rowSecurity";
import {
  namedQueryHealth,
  namedQueryHealthColor,
  namedQueryHealthReason,
  type NamedQueryHealthStatus,
} from "../../utils/namedQueryHealth";
import type {
  BuilderDefinition,
  Dimension,
  NamedQuery,
  NamedSet,
  NamedSetCreate,
  NamedSetPreviewResponse,
  NamedSetValidateResponse,
  VersionEntry,
} from "../../api/types";
import {
  invalidateDeployedNamedObjects,
  useDeployedNamedObjects,
  retainedOperandModelIds,
  useNamedQueries,
  useTargetAvailability,
  useMeasures,
  useUserPreferences,
} from "../../api/hooks";
import { isTenantAdmin } from "../../auth/currentUser";
import { useBuilderStore } from "../../store/builderStore";
import { useModelEditorStore, useModelNeedsSaveOrDeploy } from "../../store/useModelEditorStore";
import { useConfirm } from "../Confirm";
import { recordCreate, recordUpdate, recordDelete } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import EntityImpactSummary from "./EntityImpactSummary";
import TemplateGalleryDialog from "./TemplateGalleryDialog";
import NamedQueryEditor, { namedQueryToPayload } from "./NamedQueryEditor";
import type { NamedSetTemplate } from "./templates";
import { LIST_TYPE_LABELS, CERT_COLORS } from "./namedSetPresentation";

type DialogMode = "create" | "edit";
type DialogTab = "basics" | "rule" | "scope" | "preview" | "history";
type ListType = "fixed" | "dynamic_top_n" | "filtered" | "advanced_mdx" | "sql_fixed";
/** Top-level kind selector: MDX Named Sets, Tessallite Named Lists, and
 *  Named Queries (record sets) — strategy §12. */
type ListKind = "mdx" | "tessallite" | "named_query";
/** Definition type within a Tessallite Named List. */
type TessDefinitionType = "fixedMembers" | "topN" | "filter" | "sql_query";

/** Bug-7963: shared query key constant so list query and refresh
 *  invalidation use the same key. Exported so the canvas-history registry
 *  (F-026-05) can assert its invalidation key stays aligned with this prefix. */
export const NAMED_SETS_QUERY_KEY_PREFIX = "namedSets";

/** Match the SQL list placeholder rule in shared/named_object_names.py. */
const REFERENCE_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

interface FormState {
  name: string;
  display_name: string;
  description: string;
  display_folder: string;
  scope: number;
  expression: string;
  dimensions: string;
  list_type: ListType;
  certification_status: string;
  // Fixed members builder (MDX)
  fixed_dimension: string;
  fixed_hierarchy: string;
  fixed_members: string[];
  // Top N builder
  topn_entity: string;
  topn_count: string;
  topn_measure: string;
  topn_direction: "top" | "bottom";
  // Filter builder
  filter_entity: string;
  filter_conditions: { field: string; operator: string; value: string }[];
  filter_logic: "AND" | "OR";
  // Tessallite Named List fields
  tess_definition_type: TessDefinitionType;
  tess_dimension: string;
  tess_column_id: string;
  tess_data_type: "string" | "number";
  tess_members: NamedListMember[];
  tess_sql_query: string;
  tess_last_refreshed_at: string | null;
}

type NamedListMember = string | number | null;

const NUMBER_MEMBER = /^([+-]?)([0-9]*)(?:\.([0-9]*))?(?:[eE]([+-]?[0-9]+))?$/;

function numberMemberKey(value: string): string | undefined {
  const match = NUMBER_MEMBER.exec(value);
  if (!match || match[0] !== value) return undefined;
  const [, sign, whole, fraction = "", exponent = "0"] = match;
  if (!whole && !fraction) return undefined;
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  const scale = BigInt(exponent) + BigInt(digits.length - significant.length - fraction.length);
  return `${sign === "-" ? "-" : ""}${significant}e${scale}`;
}

function listMemberKey(member: NamedListMember, dataType: FormState["tess_data_type"]) {
  if (member === null) return null;
  return dataType === "number" ? numberMemberKey(String(member)) : String(member);
}

const EMPTY: FormState = {
  name: "",
  display_name: "",
  description: "",
  display_folder: "",
  scope: 2,
  expression: "",
  dimensions: "",
  list_type: "fixed",
  certification_status: "draft",
  fixed_dimension: "",
  fixed_hierarchy: "",
  fixed_members: [],
  topn_entity: "",
  topn_count: "10",
  topn_measure: "",
  topn_direction: "top",
  filter_entity: "",
  filter_conditions: [{ field: "", operator: ">", value: "" }],
  filter_logic: "AND",
  tess_definition_type: "fixedMembers",
  tess_dimension: "",
  tess_column_id: "",
  tess_data_type: "string",
  tess_members: [],
  tess_sql_query: "",
  tess_last_refreshed_at: null,
};


const MDX_LIST_TYPE_OPTIONS: ListType[] = [
  "fixed",
  "dynamic_top_n",
  "filtered",
  "advanced_mdx",
];

/** Returns the kind for a given list_type. */
function listTypeToKind(listType: string | null): ListKind {
  return listType === "sql_fixed" ? "tessallite" : "mdx";
}

/** Returns the effective path badge label i18n key. */
function pathBadgeKey(listType: string | null): string {
  return listType === "sql_fixed"
    ? "namedSets.pathBadgeSql"
    : "namedSets.pathBadgeXmla";
}


const FILTER_OPERATORS = [
  { value: ">", label: ">" },
  { value: ">=", label: ">=" },
  { value: "<", label: "<" },
  { value: "<=", label: "<=" },
  { value: "=", label: "=" },
  { value: "!=", label: "!=" },
];

/** Map a persisted named-set definition for undo/redo. */
function namedSetToPayload(ns: NamedSet): Record<string, unknown> {
  let definition = ns.builder_definition;
  if (definition && isCalculatedDefinition(definition)) {
    const { members, refresh_context, last_refreshed_at, saved_query, ...rule } =
      definition as BuilderDefinition & { saved_query?: unknown };
    definition = rule;
  }
  // Use ?? null (not ?? undefined) so undo actively resets a newly-set field
  // back to null via the PATCH (Fable review finding 3).
  return {
    name: ns.name,
    display_name: ns.display_name ?? null,
    description: ns.description ?? null,
    display_folder: ns.display_folder ?? null,
    scope: ns.scope,
    dimensions: ns.dimensions ?? null,
    list_type: ns.list_type ?? null,
    ...(definition
      ? { builder_definition: definition }
      : { expression: ns.expression }),
  };
}

function isCalculatedDefinition(definition: BuilderDefinition) {
  return definition.type === "topN" || definition.type === "filter" || definition.type === "sql_query";
}

function buildBuilderDefinition(form: FormState): BuilderDefinition | null {
  switch (form.list_type) {
    case "fixed":
      if (!form.fixed_dimension || form.fixed_members.length === 0) return null;
      return {
        type: "fixedMembers",
        dimension: form.fixed_dimension,
        hierarchy: form.fixed_hierarchy || form.fixed_dimension,
        members: form.fixed_members,
      };
    case "sql_fixed": {
      const defType = form.tess_definition_type;
      if (defType === "fixedMembers") {
        if (!form.tess_dimension || form.tess_members.length === 0) return null;
        return {
          type: "fixedMembers",
          dimension: form.tess_dimension,
          column_id: form.tess_column_id || undefined,
          data_type: form.tess_data_type,
          members: form.tess_members,
        };
      }
      if (defType === "topN") {
        if (!form.topn_entity || !form.topn_count || !form.topn_measure) return null;
        return {
          type: "topN",
          entity: form.topn_entity,
          count: Number(form.topn_count),
          measure: form.topn_measure,
          direction: form.topn_direction,
          data_type: form.tess_data_type,
          // Bug-7948: store dimension + column_id per spec 6.2.
          dimension: form.topn_entity,
          column_id: form.tess_column_id || undefined,
        };
      }
      if (defType === "filter") {
        if (!form.filter_entity || form.filter_conditions.length === 0) return null;
        return {
          type: "filter",
          entity: form.filter_entity,
          conditions: form.filter_conditions
            .filter((c) => c.field && c.value)
            .map((c) => ({
              field: c.field,
              operator: c.operator,
              value: isNaN(Number(c.value)) ? c.value : Number(c.value),
            })),
          logic: form.filter_logic,
          data_type: form.tess_data_type,
          // Bug-7948: store dimension + column_id per spec 6.2.
          dimension: form.filter_entity,
          column_id: form.tess_column_id || undefined,
        };
      }
      if (defType === "sql_query") {
        if (!form.tess_sql_query.trim()) return null;
        return {
          type: "sql_query",
          query: form.tess_sql_query,
          data_type: form.tess_data_type,
          // Bug-7948: dimension/column_id optional for sql_query (not determinable).
          dimension: undefined,
          column_id: undefined,
        };
      }
      return null;
    }
    case "dynamic_top_n":
      if (!form.topn_entity || !form.topn_count || !form.topn_measure) return null;
      return {
        type: "topN",
        entity: form.topn_entity,
        count: Number(form.topn_count),
        measure: form.topn_measure,
        direction: form.topn_direction,
      };
    case "filtered":
      if (!form.filter_entity || form.filter_conditions.length === 0) return null;
      return {
        type: "filter",
        entity: form.filter_entity,
        conditions: form.filter_conditions
          .filter((c) => c.field && c.value)
          .map((c) => ({
            field: c.field,
            operator: c.operator,
            value: isNaN(Number(c.value)) ? c.value : Number(c.value),
          })),
        logic: form.filter_logic,
      };
    default:
      return null;
  }
}

export default function NamedSetsPanel() {
  const { projectId = "", modelId = "" } = useParams();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const storeReadOnly = useBuilderStore((s) => s.readOnly);
  const canEdit = !storeReadOnly;  // Bug-8784: backend caller_can_author is authoritative
  const t = useT();
  const selections = useBuilderStore((s) => s.workingSelections);
  const availability = useTargetAvailability(projectId, modelId, {
    query: true,
    foreignModelIds: storeReadOnly ? retainedOperandModelIds(selections, projectId, modelId) : [],
  });
  const working = availability.working;
  const definitionScope = availability.scoped ? working.scope : undefined;

  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogMode, setDialogMode] = useState<DialogMode>("create");
  const [dialogTab, setDialogTab] = useState<DialogTab>("basics");
  const [editId, setEditId] = useState<string | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [templateGalleryOpen, setTemplateGalleryOpen] = useState(false);
  const [validation, setValidation] = useState<NamedSetValidateResponse | null>(null);
  const [previewData, setPreviewData] = useState<NamedSetPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [memberOptions, setMemberOptions] = useState<string[]>([]);
  // Bug-8453 / R4 finding 3: the empty picker is a permissions outcome.
  const [membersRowSecurityDenied, setMembersRowSecurityDenied] =
    useState(false);
  const [membersTruncated, setMembersTruncated] = useState(false);
  const [membersLoading, setMembersLoading] = useState(false);
  /** Drawer-level filter: which kind of named sets to show in the list. */
  const [drawerKind, setDrawerKind] = useState<ListKind>("mdx");
  /** Dialog-level kind: scoped to the create/edit dialog lifecycle. */
  const [dialogKind, setDialogKind] = useState<ListKind>("mdx");
  const [tessMemberInput, setTessMemberInput] = useState("");
  const [tessPasteInput, setTessPasteInput] = useState("");
  const [tessMemberError, setTessMemberError] = useState<string | null>(null);
  const [tessPasteError, setTessPasteError] = useState<string | null>(null);
  const [copyFeedback, setCopyFeedback] = useState(false);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const needsSaveOrDeploy = useModelNeedsSaveOrDeploy();
  const [refreshLoading, setRefreshLoading] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const [refreshRequiresDeploy, setRefreshRequiresDeploy] = useState(false);
  const [refreshedMembers, setRefreshedMembers] = useState<NamedListMember[]>([]);
  // Bug-7942: track the initial edit form state to detect dirty (unsaved) changes.
  const editFormSnapshotRef = useRef<FormState | null>(null);
  const editRuleSnapshotRef = useRef<string>("");

  // Clean up copy-feedback timer on unmount
  useEffect(() => () => {
    if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
  }, []);

  const { data: prefs, refetch: refetchPrefs } = useUserPreferences(projectId, modelId);
  const favouriteIds = useMemo(() => new Set(prefs?.favourites?.named_set ?? []), [prefs]);
  const recentIds = useMemo(() => prefs?.recently_used?.named_set ?? [], [prefs]);

  const toggleFavourite = useCallback(
    async (nsId: string) => {
      if (setUnavailable(nsId)) return;
      // Bug-7450: send the desired state so a retry or second tab cannot flip it back.
      await preferencesApi.toggleFavourite(projectId, modelId, {
        entity_type: "named_set",
        entity_id: nsId,
        favourited: !favouriteIds.has(nsId),
      });
      refetchPrefs();
    },
    [projectId, modelId, refetchPrefs, favouriteIds, working.contextKey],
  );

  const recordRecentlyUsed = useCallback(
    (nsId: string) => {
      if (setUnavailable(nsId)) return;
      preferencesApi.recordRecentlyUsed(projectId, modelId, { entity_type: "named_set", entity_id: nsId })
        .then(() => refetchPrefs())
        .catch(() => {});
    },
    [projectId, modelId, refetchPrefs, working.contextKey],
  );

  const queryKey = [NAMED_SETS_QUERY_KEY_PREFIX, projectId, modelId];

  const { data: sets = [], isLoading } = useQuery({
    queryKey,
    queryFn: () => namedSetsApi.list(projectId, modelId),
    enabled: Boolean(projectId && modelId),
  });
  const deployedVersionId = working.model.data?.deployed_version_id;
  const previousDeployment = useRef(deployedVersionId);
  useEffect(() => {
    if (deployedVersionId === undefined) return;
    const previous = previousDeployment.current;
    previousDeployment.current = deployedVersionId;
    if (previous !== undefined && previous !== deployedVersionId) {
      void qc.invalidateQueries({ queryKey: [NAMED_SETS_QUERY_KEY_PREFIX, projectId, modelId], exact: true });
    }
  }, [deployedVersionId, modelId, projectId, qc]);
  const editedSet = sets.find((set) => set.id === editId);
  const publicationStatus = editedSet?.published_certification_status ?? editedSet?.certification_status;

  const scopedSets = useQuery({
    queryKey: [...queryKey, "working", working.scope],
    queryFn: () => namedSetsApi.list(projectId, modelId, false, working.scope),
    enabled: availability.scoped && working.ready,
  });
  const setScopeReady = !availability.scoped || (working.ready && !!scopedSets.data && !scopedSets.isError);
  const currentSetScope = useRef({key: working.contextKey, ready: setScopeReady,
    scoped: availability.scoped, ids: new Set((scopedSets.data ?? []).map(row => row.id))});
  currentSetScope.current = {key: working.contextKey, ready: setScopeReady,
    scoped: availability.scoped, ids: new Set((scopedSets.data ?? []).map(row => row.id))};
  function setUnavailable(id: string) {
    const value = currentSetScope.current;
    return value.scoped && (!value.ready || !value.ids.has(id));
  }
  function assertSet(id: string, key = working.contextKey) {
    if (currentSetScope.current.key !== key || setUnavailable(id)) throw new Error(t("workingTarget.unavailable"));
  }
  async function validateSetDefinition(data: Record<string, unknown>, key: string) {
    availability.assertCurrent(key);
    if (!availability.scoped) return;
    const candidateKey = currentFormContext.current;
    const verdict = await namedSetsApi.validate(projectId, modelId, {
      builder_definition: data.builder_definition as BuilderDefinition | undefined,
      expression: typeof data.expression === "string" ? data.expression : undefined,
      list_type: typeof data.list_type === "string" ? data.list_type : undefined,
    }, working.scope);
    availability.assertCurrent(key);
    if (currentFormContext.current !== candidateKey) throw new Error(t("workingTarget.changed"));
    if (verdict?.is_valid !== true) throw new Error(verdict?.errors?.join("; ") || t("workingTarget.unavailable"));
  }
  const formContextKey = JSON.stringify([working.contextKey, editId, form]);
  const currentFormContext = useRef(formContextKey);
  currentFormContext.current = formContextKey;
  useEffect(() => {
    setPreviewData(null); setPreviewError(null); setValidation(null); setMemberOptions([]); setPreviewLoading(false);
    setRefreshError(null); setRefreshLoading(false); setRefreshedMembers([]);
  }, [working.contextKey, working.ready]);
  const { data: dims = [] } = useQuery({
    queryKey: ["dimensions", projectId, modelId],
    queryFn: () => dimensionsApi.list(projectId, modelId),
    enabled: Boolean(projectId && modelId),
  });

  // The gallery names a built-in template's example fields this model lacks;
  // a copied template is then authored and validated like any other set.
  const { data: measures = [] } = useMeasures(projectId, templateGalleryOpen ? modelId : "");
  const templateFields = {
    measures: new Set(measures.filter(m => availability.allows("measure", m.id)).map(m => m.name)),
    dimensions: new Set(dims.filter(d => availability.allows("dimension", d.id)).map(d => d.name)),
  };

  // --- Named Queries (strategy §12) — list + editor dialog state ---
  const viewerPending = working.loading || working.metadataPending ||
    (working.ready && availability.scoped && availability.surface.isFetching);
  const viewerReady = !viewerPending && working.ready && availability.ready;
  const emptyPublication = !canEdit && !viewerPending && working.undeployed;
  const { data: namedQueries = [], isLoading: nqPending, isError: nqError } = useNamedQueries(
    projectId, modelId, canEdit ? undefined : { scope: working.scope, ready: viewerReady },
  );
  const nqLoadError = canEdit || viewerReady ? nqError : !viewerPending && !emptyPublication;
  const nqLoading = !emptyPublication && nqPending && !nqLoadError;
  const scopedNamedObjects = useDeployedNamedObjects(
    projectId, modelId, working.scope, canEdit && availability.scoped && working.ready,
  );
  const nqScopeReady = !canEdit || !availability.scoped || (working.ready && !scopedNamedObjects.isError &&
    scopedNamedObjects.data?.model_id === modelId &&
    scopedNamedObjects.data.deployed_version_id === working.scope.deployedVersionId);
  const currentNqScope = useRef({key: working.contextKey, ready: nqScopeReady,
    scoped: canEdit && availability.scoped, ids: new Set<string>()});
  currentNqScope.current = {key: working.contextKey, ready: nqScopeReady,
    scoped: canEdit && availability.scoped, ids: new Set((scopedNamedObjects.data?.named_queries ?? [])
      .filter(row => row.id && row.sql_usable).map(row => row.id!))};
  function nqUnavailable(id: string) {
    const value = currentNqScope.current;
    return value.scoped && (!value.ready || !value.ids.has(id));
  }
  function assertNq(id: string, key: string) {
    if (!canEdit || currentNqScope.current.key !== key || nqUnavailable(id))
      throw new Error(t("workingTarget.unavailable"));
  }
  const [nqEditorOpen, setNqEditorOpen] = useState(false);
  const [nqEditorMode, setNqEditorMode] = useState<"create" | "edit">("create");
  const [nqEditorInitial, setNqEditorInitial] = useState<NamedQuery | null>(null);

  const deleteNqMut = useMutation({
    mutationFn: async (nq: NamedQuery) => {
      assertNq(nq.id, working.contextKey);
      await namedQueriesApi.delete(projectId, modelId, nq.id);
      return { nq, projectId, modelId };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: async ({ nq, projectId, modelId }, _nq, visit) => {
      // Bug-8227 mirror: undo re-creates the deleted Named Query.
      recordDelete(visit, "namedQuery", nq.id, namedQueryToPayload(nq));
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["namedQueries", projectId, modelId] }),
        invalidateDeployedNamedObjects(qc, projectId, modelId),
      ]);
    },
  });

  async function handleDeleteNq(nq: NamedQuery) {
    const key = working.contextKey;
    if (!canEdit || nqUnavailable(nq.id)) return;
    const ok = await confirm({
      title: t("namedQueries.deleteConfirm"),
      message: t("namedQueries.deleteMessage", { name: nq.display_name || nq.name }),
      confirmLabel: t("namedQueries.delete"),
    });
    if (ok) { try { assertNq(nq.id, key); deleteNqMut.mutate(nq); } catch (err) { setError((err as Error).message); } }
  }

  function openCreateNq() {
    setNqEditorMode("create");
    setNqEditorInitial(null);
    setNqEditorOpen(true);
  }

  function openEditNq(nq: NamedQuery) {
    if (nqUnavailable(nq.id)) return;
    setNqEditorMode("edit");
    setNqEditorInitial(nq);
    setNqEditorOpen(true);
  }

  function closeNqEditor() {
    setNqEditorOpen(false);
  }

  function nqHealthLabel(status: NamedQueryHealthStatus): string {
    return t(
      status === "fresh"
        ? "namedQueries.healthFresh"
        : status === "failed"
          ? "namedQueries.healthFailed"
          : "namedQueries.healthStale",
    );
  }

  const createMut = useMutation({
    mutationFn: async (data: NamedSetCreate) => {
      const key = working.contextKey;
      await validateSetDefinition(data as unknown as Record<string, unknown>, key);
      const created = await namedSetsApi.create(projectId, modelId, data);
      return { created, data, key };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ created, data, key }, _data, visit) => {
      // Bug-8227: record the create so undo removes it / redo re-creates it.
      recordCreate(visit, "namedSet", created.id, data as unknown as Record<string, unknown>);
      qc.invalidateQueries({ queryKey });
      if (currentSetScope.current.key === key) closeDialog();
    },
    onError: (err: any) =>
      setError(extractApiError(err, t("namedSets.errorCreate"))),
  });

  const updateMut = useMutation({
    mutationFn: async ({ id, data }: { id: string; data: Record<string, unknown> }) => {
      const prior = sets.find((s) => s.id === id);
      const priorDefinition = prior ? namedSetToPayload(prior) : null;
      const definition = { ...data };
      delete definition.certification_status;
      const key = working.contextKey;
      let undoDefinition = priorDefinition;
      assertSet(id, key);
      if (definition.builder_definition || definition.expression !== undefined) {
        await validateSetDefinition(definition, key);
      } else if (priorDefinition) {
        await validateSetDefinition(priorDefinition, key);
        const { builder_definition, ...priorMetadata } = priorDefinition;
        undoDefinition = priorMetadata;
      }
      assertSet(id, key);
      const updated = await namedSetsApi.update(projectId, modelId, id, data);
      const certification = updated.certification_change;
      return {
        id, key, definition, undoDefinition,
        definitionChanged: !certification ||
          JSON.stringify(priorDefinition) !== JSON.stringify(namedSetToPayload(updated)),
        certification,
        definitionCertification: updated.definition_certification_change,
      };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ id, key, definition, undoDefinition, definitionChanged, certification, definitionCertification }, _variables, visit) => {
      if (undoDefinition && definitionChanged) {
        // A combined save is one API write but has two independently undoable
        // edits. Neither is recorded once the visit it started in has ended.
        if (certification && visit === captureHistoryVisit()) {
          const editor = useModelEditorStore.getState();
          if (editor.modelId === modelId) editor.markDirty();
        }
        // Definition history replays draft governance only. A combined save
        // leaves it to the separate certification step to apply promotion.
        if (definitionCertification) {
          recordUpdate(visit, "namedSet", id,
            { ...undoDefinition, certification_replay: definitionCertification.before },
            { ...definition, certification_replay: definitionCertification.after },
          );
        } else {
          recordUpdate(visit, "namedSet", id, undoDefinition, definition);
        }
      }
      if (certification) {
        recordUpdate(visit, "namedSet", id,
          { certification_replay: certification.before },
          { certification_replay: certification.after },
        );
      }
      qc.invalidateQueries({ queryKey });
      if (currentSetScope.current.key === key) closeDialog();
    },
    onError: (err: any) =>
      setError(extractApiError(err, t("namedSets.errorUpdate"))),
  });

  const deleteMut = useMutation({
    mutationFn: async (ns: NamedSet) => {
      assertSet(ns.id);
      const recovery = await namedSetsApi.deleteForUndo(projectId, modelId, ns.id);
      return { id: ns.id, recovery };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ id, recovery }, _ns, visit) => {
      recordDelete(visit, "namedSet", id, { __recovery_token: recovery.recovery_token });
      qc.invalidateQueries({ queryKey });
    },
  });

  const certifyMut = useMutation({
    mutationFn: async (id: string) => { const key = working.contextKey; assertSet(id, key); await namedSetsApi.certify(projectId, modelId, id); return key; },
    onSuccess: (key) => {
      qc.invalidateQueries({ queryKey });
      if (currentSetScope.current.key === key) closeDialog();
    },
    onError: (err: any) =>
      setError(err?.response?.data?.detail ?? t("namedSets.errorCertify")),
  });

  const deprecateMut = useMutation({
    mutationFn: async ({ id, replacementId }: { id: string; replacementId?: string }) => {
      const key = working.contextKey;
      assertSet(id, key); if (replacementId) assertSet(replacementId);
      await namedSetsApi.deprecate(projectId, modelId, id, { replacement_id: replacementId || null });
      return key;
    },
    onSuccess: (key) => {
      qc.invalidateQueries({ queryKey });
      if (currentSetScope.current.key === key) closeDialog();
    },
    onError: (err: any) =>
      setError(err?.response?.data?.detail ?? t("namedSets.errorDeprecate")),
  });

  const withdrawMut = useMutation({
    mutationFn: async ({ id, key }: { id: string; key: string; initialForm: FormState }) => {
      assertSet(id, key);
      return namedSetsApi.update(projectId, modelId, id, { certification_status: "draft" });
    },
    onSuccess: (updated, { key, initialForm }) => {
      qc.invalidateQueries({ queryKey });
      if (currentSetScope.current.key === key && editFormSnapshotRef.current === initialForm) {
        editFormSnapshotRef.current = { ...initialForm, certification_status: updated.certification_status };
        setForm((current) => ({ ...current, certification_status: updated.certification_status }));
      }
    },
    onError: (err, { key, initialForm }) => {
      if (currentSetScope.current.key === key && editFormSnapshotRef.current === initialForm) {
        setError(extractApiError(err, t("namedSets.errorWithdrawCertification")));
      }
    },
  });

  const revertMut = useMutation({
    mutationFn: async ({ id, versionNumber }: { id: string; versionNumber: number }) => {
      const key = working.contextKey;
      assertSet(id, key);
      if (availability.scoped) {
        const candidate = versions.find(version => version.version_number === versionNumber)?.snapshot;
        if (!candidate) throw new Error(t("workingTarget.unavailable"));
        await validateSetDefinition(candidate, key);
        assertSet(id, key);
      }
      await namedSetsApi.revert(projectId, modelId, id, versionNumber);
      return key;
    },
    onSuccess: (key) => {
      qc.invalidateQueries({ queryKey });
      setVersions([]);
      if (currentSetScope.current.key === key) closeDialog();
    },
    onError: (err: any) =>
      setError(err?.response?.data?.detail ?? t("namedSets.errorRevert")),
  });

  const [versions, setVersions] = useState<VersionEntry[]>([]);
  const [versionsLoading, setVersionsLoading] = useState(false);
  const [deprecateReplacementId, setDeprecateReplacementId] = useState("");
  const isAdmin = isTenantAdmin();

  const loadVersions = useCallback(
    async (nsId: string) => {
      setVersionsLoading(true);
      try {
        const v = await namedSetsApi.versions(projectId, modelId, nsId);
        setVersions(v);
      } catch {
        setVersions([]);
      } finally {
        setVersionsLoading(false);
      }
    },
    [projectId, modelId],
  );

  useEffect(() => {
    if (dialogTab === "history" && editId) {
      loadVersions(editId);
    }
  }, [dialogTab, editId, loadVersions]);

  useEffect(() => {
    setMembersTruncated(false);
    if (!form.fixed_dimension || form.list_type !== "fixed" || !modelId || !working.ready || !availability.ready) {
      setMemberOptions([]);
      return;
    }
    let cancelled = false;
    // R5 finding F8: reset per fetch. Set only in .then(), the flag lingered
    // from a denied dimension onto the next one's failed fetch.
    setMembersRowSecurityDenied(false);
    setMembersLoading(true);
    queryRouterApiClient
      .discoverMembers(modelId, form.fixed_dimension, working.scope)
      .then((res) => {
        if (!cancelled) {
          // Bug-8453 / R4 finding 3: a row-security deny-all returns zero
          // members. Rendering that as an empty picker tells the modeller the
          // dimension has no members, which is a statement about the model
          // rather than about their own access.
          setMembersRowSecurityDenied(rowSecurityDeniedAll(res));
          setMembersTruncated(res.truncated === true);
          setMemberOptions(res.members.map((m) => m.name || m.key));
        }
      })
      .catch(() => {
        if (!cancelled) setMemberOptions([]);
      })
      .finally(() => {
        if (!cancelled) setMembersLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [form.fixed_dimension, form.list_type, modelId, working.contextKey, working.ready, availability.ready]);

  function resetWithdrawal(initialForm: FormState | null = null) {
    editFormSnapshotRef.current = initialForm;
    withdrawMut.reset();
  }

  function openCreate(kind: ListKind = "mdx") {
    resetWithdrawal();
    const initial = kind === "tessallite"
      ? { ...EMPTY, list_type: "sql_fixed" as ListType }
      : EMPTY;
    setForm(initial);
    setDialogKind(kind);
    setDialogMode("create");
    setDialogTab("basics");
    setEditId(null);
    setError(null);
    setValidation(null);
    setPreviewData(null);
    setVersions([]);
    setDeprecateReplacementId("");
    setTessMemberInput("");
    setTessPasteInput("");
    setTessMemberError(null);
    setTessPasteError(null);
    setDialogOpen(true);
  }

  function applyNamedSetTemplate(template: NamedSetTemplate) {
    resetWithdrawal();
    setForm({
      ...EMPTY,
      name: template.name,
      display_name: template.display_name,
      description: template.description,
      display_folder: template.display_folder,
      expression: template.set_expression,
      list_type: template.builder_type,
    });
    // Templates are MDX-only; reset kind and Tessallite state
    setDialogKind("mdx");
    setDialogMode("create");
    setDialogTab("basics");
    setEditId(null);
    setError(null);
    setValidation(null);
    setPreviewData(null);
    setVersions([]);
    setDeprecateReplacementId("");
    setTessMemberInput("");
    setTessPasteInput("");
    setTessMemberError(null);
    setTessPasteError(null);
    setDialogOpen(true);
  }

  function openEdit(ns: NamedSet) {
    const bd = ns.builder_definition;
    const isSqlFixed = ns.list_type === "sql_fixed";
    const initialForm: FormState = {
      name: ns.name,
      display_name: ns.display_name ?? "",
      description: ns.description ?? "",
      display_folder: ns.display_folder ?? "",
      scope: ns.scope,
      expression: ns.expression,
      dimensions: ns.dimensions ?? "",
      list_type: (ns.list_type as ListType) ?? "advanced_mdx",
      certification_status: ns.certification_status ?? "draft",
      fixed_dimension: isSqlFixed ? "" : (bd?.dimension ?? ""),
      fixed_hierarchy: isSqlFixed ? "" : (bd?.hierarchy ?? ""),
      fixed_members: !isSqlFixed && bd?.type === "fixedMembers" ? ((bd.members as string[]) ?? []) : [],
      topn_entity: bd?.entity ?? "",
      topn_count: bd?.count != null ? String(bd.count) : "10",
      topn_measure: bd?.measure ?? "",
      topn_direction: bd?.direction ?? "top",
      filter_entity: bd?.entity ?? "",
      filter_conditions:
        (bd?.conditions as { field: string; operator: string; value: string }[]) ??
        [{ field: "", operator: ">", value: "" }],
      filter_logic: (bd?.logic as "AND" | "OR") ?? "AND",
      tess_definition_type: isSqlFixed ? ((bd?.type as TessDefinitionType) ?? "fixedMembers") : "fixedMembers",
      tess_dimension: isSqlFixed && bd?.type === "fixedMembers" ? (bd?.dimension ?? "") : "",
      tess_column_id: isSqlFixed ? (bd?.column_id ?? "") : "",
      tess_data_type: isSqlFixed ? (bd?.data_type ?? "string") : "string",
      tess_members: isSqlFixed && bd?.type === "fixedMembers" ? ((bd.members as NamedListMember[]) ?? []) : [],
      tess_sql_query: isSqlFixed && bd?.type === "sql_query" ? (bd?.query ?? "") : "",
      tess_last_refreshed_at: isSqlFixed
        ? (ns.trust_meta?.last_refreshed_at ?? bd?.last_refreshed_at ?? null)
        : null,
    };
    setForm(initialForm);
    setDialogKind(listTypeToKind(ns.list_type));
    setDialogMode("edit");
    setDialogTab("basics");
    setEditId(ns.id);
    setError(null);
    setValidation(null);
    setPreviewData(null);
    setVersions([]);
    setDeprecateReplacementId("");
    setTessMemberInput("");
    setTessPasteInput("");
    setTessMemberError(null);
    setTessPasteError(null);
    setDialogOpen(true);
    // Bug-7942: snapshot the initial form state for dirty detection.
    resetWithdrawal(initialForm);
    editRuleSnapshotRef.current = JSON.stringify([initialForm.list_type, buildBuilderDefinition(initialForm)]);
    recordRecentlyUsed(ns.id);
  }

  function closeDialog() {
    resetWithdrawal();
    setDialogOpen(false);
    setError(null);
    setValidation(null);
    setPreviewData(null);
    setTessMemberInput("");
    setTessPasteInput("");
    setTessMemberError(null);
    setTessPasteError(null);
    setCopyFeedback(false);
    setRefreshLoading(false);
    setRefreshError(null);
    setRefreshRequiresDeploy(false);
    setRefreshedMembers([]);
  }

  const builderDefinition = useMemo(() => buildBuilderDefinition(form), [form]);
  const savedRule = dialogMode === "edit" &&
    JSON.stringify([form.list_type, builderDefinition]) === editRuleSnapshotRef.current;

  function handleSave() {
    const payload: Record<string, unknown> = {
      name: form.name,
      display_name: form.display_name || undefined,
      description: form.description || undefined,
      display_folder: form.display_folder || undefined,
      scope: form.scope,
      dimensions: form.dimensions || undefined,
      list_type: form.list_type,
    };
    if (builderDefinition) {
      if (!savedRule || !isCalculatedDefinition(builderDefinition)) {
        payload.builder_definition = builderDefinition;
      }
    } else {
      payload.expression = form.expression;
    }

    if (dialogMode === "create") {
      createMut.mutate(payload as unknown as NamedSetCreate);
    } else if (editId) {
      if (form.certification_status !== editFormSnapshotRef.current?.certification_status) {
        payload.certification_status = form.certification_status;
      }
      updateMut.mutate({ id: editId, data: payload });
    }
  }

  const handleValidate = useCallback(async () => {
    try {
      const builderDef = buildBuilderDefinition(form);
      const data = {
        list_type: form.list_type,
        ...(builderDef ? { builder_definition: builderDef } : { expression: form.expression }),
      };
      if (!working.ready) return;
      const key = formContextKey;
      const result = await namedSetsApi.validate(projectId, modelId, data, definitionScope);
      if (currentFormContext.current !== key) return;
      setValidation(result);
    } catch {
      if (currentFormContext.current === formContextKey) setValidation(null);
    }
  }, [form, projectId, modelId, working.contextKey, working.ready, formContextKey]);

  const handlePreview = useCallback(async () => {
    if (!working.ready || (editId && setUnavailable(editId))) return;
    const key = formContextKey;
    setPreviewLoading(true);
    setPreviewError(null);
    try {
      if (editId) {
        const result = await namedSetsApi.preview(projectId, modelId, editId, definitionScope);
        if (currentFormContext.current === key) setPreviewData(result);
      } else {
        const bd = buildBuilderDefinition(form);
        const result = await namedSetsApi.previewByDefinition(projectId, modelId, {
          list_type: form.list_type,
          builder_definition: bd ?? undefined,
          expression: !bd ? form.expression || undefined : undefined,
        }, definitionScope);
        if (currentFormContext.current === key) setPreviewData(result);
      }
    } catch (err) {
      if (currentFormContext.current === key) {
        setPreviewData(null);
        setPreviewError(extractApiError(err, t("namedSets.previewUnavailable")));
      }
    } finally {
      if (currentFormContext.current === key) setPreviewLoading(false);
    }
  }, [editId, projectId, modelId, form, formContextKey, working.ready, t]);

  useEffect(() => {
    if (dialogOpen && dialogTab === "preview" && dialogKind !== "tessallite") {
      handlePreview();
    }
  }, [dialogOpen, dialogTab, handlePreview, dialogKind]);

  async function handleDelete(ns: NamedSet) {
    if (setUnavailable(ns.id)) return;
    const key = working.contextKey;
    const ok = await confirm({
      title: t("namedSets.deleteConfirm"),
      message: t("namedSets.deleteMessage", { name: ns.display_name || ns.name }),
      confirmLabel: t("namedSets.delete"),
    });
    if (ok) { try { assertSet(ns.id, key); deleteMut.mutate(ns); } catch (err) { setError((err as Error).message); } }
  }

  const isPending = createMut.isPending || updateMut.isPending || withdrawMut.isPending;
  const canWithdrawCertification = canEdit && working.principalReady &&
    working.model.isSuccess && working.model.data.caller_can_admin === true;

  async function handleWithdrawCertification(id: string) {
    const initialForm = editFormSnapshotRef.current;
    if (!initialForm) return;
    const key = working.contextKey;
    const ok = await confirm({
      title: t("namedSets.withdrawCertification"),
      message: t("namedSets.withdrawCertificationMessage"),
      confirmLabel: t("namedSets.withdrawCertification"),
    });
    if (ok && editFormSnapshotRef.current === initialForm) {
      setError(null);
      withdrawMut.mutate({ id, key, initialForm });
    }
  }
  const nameValid = form.name.trim().length > 0;
  const isTessallite = dialogKind === "tessallite";
  const referenceNameReads = REFERENCE_NAME_RE.test(form.name);
  // The naming rule applies to a new name. An existing name cannot be edited here.
  const newNameInvalid = dialogMode === "create" && isTessallite && !referenceNameReads;
  const isDynamicTess = isTessallite && form.tess_definition_type !== "fixedMembers";
  const calculatedPreview = useQuery({
    queryKey: [...queryKey, "preview", editId, working.contextKey, working.scope],
    queryFn: () => namedSetsApi.preview(projectId, modelId, editId!, definitionScope, true),
    enabled: dialogOpen && dialogTab === "preview" && isDynamicTess && savedRule &&
      !!editId && working.ready && !setUnavailable(editId),
  });
  const calculatedResult = savedRule && working.ready && !!editId && !setUnavailable(editId) &&
    !calculatedPreview.isFetching && !calculatedPreview.isError ? calculatedPreview.data : undefined;
  // Bug-7942: detect dirty form for Refresh button disable.
  const formDirty = useMemo(() => {
    if (dialogMode !== "edit") return false;
    return JSON.stringify(form) !== JSON.stringify(editFormSnapshotRef.current);
  }, [form, dialogMode]);
  const hasRule =
    form.list_type === "advanced_mdx"
      ? form.expression.trim().length > 0
      : buildBuilderDefinition(form) !== null;

  async function handleRefresh() {
    if (availability.scoped) { setRefreshError(t("workingScope.sharedArtifact")); return; }
    if (!editId || setUnavailable(editId) || !working.ready) return;
    const key = formContextKey;
    setRefreshLoading(true);
    setRefreshError(null);
    setRefreshRequiresDeploy(false);
    try {
      const updated = await namedSetsApi.refresh(projectId, modelId, editId, working.scope);
      if (currentFormContext.current !== key) return;
      setRefreshRequiresDeploy(updated.deploy_required);
      const bd = updated.builder_definition;
      setRefreshedMembers((bd?.members as NamedListMember[]) ?? []);
      setForm((prev) => ({
        ...prev,
        tess_last_refreshed_at:
          updated.trust_meta?.last_refreshed_at ?? bd?.last_refreshed_at ?? null,
      }));
      qc.invalidateQueries({ queryKey });
    } catch (err: unknown) {
      const detail =
        err && typeof err === "object" && "response" in err
          ? ((err as { response?: { data?: { detail?: string } } }).response?.data?.detail ?? String(err))
          : String(err);
      if (currentFormContext.current === key) setRefreshError(detail);
    } finally {
      if (currentFormContext.current === key) setRefreshLoading(false);
    }
  }

  function addTessMember(member: NamedListMember): string | null {
    if (form.tess_members.length >= namedSetsApi._cachedMemberCap) {
      return t("namedSets.memberEditorCapReached", { cap: String(namedSetsApi._cachedMemberCap) });
    }
    const key = listMemberKey(member, form.tess_data_type);
    if (key === undefined) {
      return t("namedSets.memberEditorInvalidNumber", { value: String(member) });
    }
    if (form.tess_members.some((existing) => listMemberKey(existing, form.tess_data_type) === key)) {
      return t("namedSets.memberEditorDuplicate", { value: memberCaption(member) });
    }
    setForm((prev) => ({ ...prev, tess_members: [...prev.tess_members, member] }));
    return null;
  }

  function memberCaption(member: NamedListMember) {
    const nullLabel = t("hierarchyTree.nullValue");
    const emptyLabel = t("hierarchyTree.emptyValue");
    if (member === null) return nullLabel;
    if (member === "") return emptyLabel;
    const value = String(member);
    return value === nullLabel || value === emptyLabel || value.startsWith('"') ? JSON.stringify(value) : value;
  }

  function handleTessMemberKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Enter") {
      e.preventDefault();
      handleTessMemberAdd();
    }
  }

  function handleTessMemberAdd() {
    const value = form.tess_data_type === "number" ? tessMemberInput.trim() : tessMemberInput;
    const err = value === "" ? t("namedSets.memberEditorEmpty") : addTessMember(value);
    setTessMemberError(err);
    if (!err) setTessMemberInput("");
  }

  function handleTessPasteImport() {
    const tokens = tessPasteInput.split(/[,\n\r]+/).map((value) => value.trim()).filter(Boolean);
    const errors: string[] = [];
    const rejected: string[] = [];
    const newMembers = [...form.tess_members];
    const keys = new Set(newMembers.map((member) => listMemberKey(member, form.tess_data_type)));
    for (const token of tokens) {
      const key = listMemberKey(token, form.tess_data_type);
      if (key === undefined) {
        errors.push(t("namedSets.memberEditorInvalidNumber", { value: token }));
      } else if (keys.has(key)) {
        continue;
      } else if (newMembers.length >= namedSetsApi._cachedMemberCap) {
        errors.push(t("namedSets.memberEditorCapReached", { cap: String(namedSetsApi._cachedMemberCap) }));
      } else {
        keys.add(key);
        newMembers.push(token);
        continue;
      }
      rejected.push(token);
    }
    setForm((prev) => ({ ...prev, tess_members: newMembers }));
    setTessPasteInput(rejected.join(", "));
    setTessPasteError(errors.length > 0 ? errors.join("; ") : null);
  }

  function removeTessMember(idx: number) {
    setForm((prev) => ({
      ...prev,
      tess_members: prev.tess_members.filter((_, i) => i !== idx),
    }));
  }

  const previewMembers = isDynamicTess
    ? (calculatedResult?.items.map(({ key }) => key) ?? [])
    : form.tess_members;
  const previewCount = isDynamicTess ? calculatedResult?.total_count : previewMembers.length;
  const nonNullMembers = previewMembers.filter((member) => member !== null);
  const numericMembers = nonNullMembers.every((member) => numberMemberKey(String(member)) !== undefined);
  const tessInFragment = nonNullMembers.length && !previewMembers.includes(null) &&
    !calculatedResult?.truncated && (form.tess_data_type === "string" || numericMembers)
    ? `IN (${nonNullMembers.map((member) => form.tess_data_type === "number"
      ? String(member)
      : `'${String(member).replace(/'/g, "''")}'`).join(", ")})`
    : "";

  const tessUsageSnippet = useMemo(() => {
    if (form.list_type !== "sql_fixed") return "";
    let dimName = "<dimension_name>";
    if (form.tess_definition_type === "fixedMembers") {
      dimName = form.tess_dimension || "<dimension_name>";
    } else if (form.tess_definition_type === "topN") {
      dimName = form.topn_entity || "<dimension_name>";
    } else if (form.tess_definition_type === "filter") {
      dimName = form.filter_entity || "<dimension_name>";
    }
    const listName = form.name || "<ListName>";
    return `WHERE ${dimName} IN (@${listName})`;
  }, [form.list_type, form.tess_definition_type, form.tess_dimension, form.topn_entity, form.filter_entity, form.name]);

  async function handleCopyToClipboard(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopyFeedback(true);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopyFeedback(false), 1500);
    } catch {
      // Fallback: silently fail
    }
  }

  function addCondition() {
    setForm({
      ...form,
      filter_conditions: [
        ...form.filter_conditions,
        { field: "", operator: ">", value: "" },
      ],
    });
  }

  function removeCondition(idx: number) {
    setForm({
      ...form,
      filter_conditions: form.filter_conditions.filter((_, i) => i !== idx),
    });
  }

  function updateCondition(
    idx: number,
    key: "field" | "operator" | "value",
    value: string,
  ) {
    const updated = [...form.filter_conditions];
    updated[idx] = { ...updated[idx], [key]: value };
    setForm({ ...form, filter_conditions: updated });
  }

  return (
    <Box sx={{ p: 2, overflow: "auto" }}>
      <Box display="flex" alignItems="center" justifyContent="space-between" mb={2}>
        <Typography variant="subtitle1" fontWeight={700}>
          {t("namedSets.title")}
        </Typography>
        {canEdit && (
          <Box display="flex" gap={1}>
            {drawerKind === "mdx" && (
              <Button size="small" startIcon={<AutoFixHighIcon />} variant="outlined" onClick={() => setTemplateGalleryOpen(true)}>
                {t("namedSets.fromTemplate")}
              </Button>
            )}
            <Button
              size="small"
              startIcon={<AddIcon />}
              variant="contained"
              onClick={() => (drawerKind === "named_query" ? openCreateNq() : openCreate(drawerKind))}
            >
              {t("namedSets.add")}
            </Button>
          </Box>
        )}
      </Box>

      <Typography variant="body2" color="text.secondary" mb={2}>
        {t("namedSets.description")}
      </Typography>

      {!isLoading && (
        <Box sx={{ mb: 2 }}>
          <ToggleButtonGroup
            value={drawerKind}
            exclusive
            onChange={(_, v) => { if (v) setDrawerKind(v); }}
            size="small"
            aria-label={t("namedSets.kindSelectorLabel")}
            data-testid="kind-selector"
          >
            <ToggleButton value="mdx">{t("namedSets.kindMdx")}</ToggleButton>
            <ToggleButton value="tessallite">{t("namedSets.kindTessallite")}</ToggleButton>
            <ToggleButton value="named_query" data-testid="kind-named-queries">
              {t("namedSets.kindNamedQueries")}
            </ToggleButton>
          </ToggleButtonGroup>
        </Box>
      )}

      {isLoading && <CircularProgress size={20} />}

      {!isLoading && drawerKind !== "named_query" && sets.length === 0 && (
        <Typography variant="body2" color="text.secondary">
          {t("namedSets.none")}
        </Typography>
      )}

      {drawerKind === "named_query" ? (
        <Box data-testid="nq-list">
          {nqLoading && <CircularProgress size={20} />}
          {nqLoadError && <Alert severity="error">{t("namedQueries.loadError")}</Alert>}
          {!nqLoading && !nqLoadError && namedQueries.length === 0 && (
            <Typography variant="body2" color="text.secondary" data-testid="nq-none">
              {t("namedQueries.none")}
            </Typography>
          )}
          <Stack spacing={1.5}>
            {namedQueries.map((nq: NamedQuery) => {
              const health = namedQueryHealth(nq);
              return (
                <Card key={nq.id} variant="outlined" aria-disabled={nqUnavailable(nq.id)}
                  title={nqUnavailable(nq.id) ? t("workingTarget.unavailable") : ""} sx={{opacity: nqUnavailable(nq.id) ? 0.45 : 1}}>
                  <CardContent sx={{ py: 1.5, "&:last-child": { pb: 1.5 } }}>
                    <Box display="flex" alignItems="center" justifyContent="space-between">
                      <Box>
                        <Typography variant="subtitle2">
                          {nq.display_name || nq.name}
                        </Typography>
                        {nq.display_name && (
                          <Typography variant="caption" color="text.secondary" fontFamily="monospace">
                            @{nq.name}
                          </Typography>
                        )}
                      </Box>
                      <Box display="flex" alignItems="center" gap={0.5}>
                        <Chip
                          label={t("namedQueries.kindChip")}
                          size="small"
                          variant="outlined"
                          color="info"
                        />
                        <Chip
                          label={t("namedSets.pathBadgeSql")}
                          size="small"
                          variant="filled"
                          color="info"
                          data-testid={`nq-channel-${nq.id}`}
                        />
                        {canEdit && <Chip
                          label={nqHealthLabel(health.status)}
                          size="small"
                          color={namedQueryHealthColor(health.status)}
                          data-testid={`nq-health-${nq.id}`}
                        />}
                        {nq.certification_status !== "draft" && (
                          <Chip
                            icon={nq.certification_status === "certified" ? <VerifiedIcon /> : undefined}
                            label={nq.certification_status}
                            size="small"
                            color={CERT_COLORS[nq.certification_status] ?? "default"}
                          />
                        )}
                        {needsSaveOrDeploy && (
                          <Tooltip title={t("namedQueries.pendingDeploy")}>
                            <span
                              tabIndex={0}
                              role="img"
                              aria-label={t("namedQueries.pendingDeploy")}
                              style={{ display: "inline-flex" }}
                              data-testid={`nq-pending-deploy-${nq.id}`}
                            >
                              <WarningAmberIcon fontSize="small" color="warning" />
                            </span>
                          </Tooltip>
                        )}
                        {canEdit && (
                          <Button size="small" startIcon={<EditIcon />} disabled={nqUnavailable(nq.id)} onClick={() => openEditNq(nq)}>
                            {t("namedSets.edit")}
                          </Button>
                        )}
                        {isAdmin && canEdit && (
                          <Button size="small" startIcon={<DeleteIcon />} disabled={nqUnavailable(nq.id)} onClick={() => handleDeleteNq(nq)}>
                            {t("namedSets.delete")}
                          </Button>
                        )}
                      </Box>
                    </Box>
                    {nq.description && (
                      <Typography variant="body2" color="text.secondary" mt={0.5}>
                        <bdi>{nq.description}</bdi>
                      </Typography>
                    )}
                    {canEdit && namedQueryHealthReason(health, t) && (
                      <Alert
                        severity={health.status === "failed" ? "error" : "warning"}
                        sx={{ mt: 1, py: 0 }}
                        icon={<BlockIcon fontSize="small" />}
                      >
                        {namedQueryHealthReason(health, t)}
                      </Alert>
                    )}
                    {canEdit && <Typography variant="caption" color="text.secondary" mt={0.5} display="block">
                      {nq.artifact?.last_refresh_at
                        ? t("namedQueries.lastRefreshed", {
                            time: formatDateTime(nq.artifact.last_refresh_at),
                          })
                        : t("namedQueries.neverRefreshed")}
                      {nq.artifact?.row_count != null
                        ? ` · ${t("namedQueries.rowCount", { count: nq.artifact.row_count })}`
                        : ""}
                    </Typography>}
                    {nq.display_folder && (
                      <Typography variant="caption" color="text.secondary" mt={0.5} display="block">
                        {t("namedSets.folder", { folder: nq.display_folder })}
                      </Typography>
                    )}
                  </CardContent>
                </Card>
              );
            })}
          </Stack>
        </Box>
      ) : (
      (() => {
        const kindFiltered = sets.filter((s: NamedSet) => listTypeToKind(s.list_type) === drawerKind);
        if (kindFiltered.length === 0 && sets.length > 0) {
          return (
            <Typography variant="body2" color="text.secondary" data-testid="kind-empty">
              {t("namedSets.noneForKind")}
            </Typography>
          );
        }
        const favSets = kindFiltered.filter((s: NamedSet) => favouriteIds.has(s.id));
        const recentSets = kindFiltered.filter((s: NamedSet) => !favouriteIds.has(s.id) && recentIds.includes(s.id));
        const otherSets = kindFiltered.filter((s: NamedSet) => !favouriteIds.has(s.id) && !recentIds.includes(s.id));
        const sections: { label: string | null; items: NamedSet[]; icon?: typeof StarIcon }[] = [];
        if (favSets.length > 0) sections.push({ label: t("namedSets.favourites"), items: favSets, icon: StarIcon });
        if (recentSets.length > 0) sections.push({ label: t("namedSets.recentlyUsed"), items: recentSets, icon: AccessTimeIcon });
        if (otherSets.length > 0 || sections.length === 0) {
          sections.push({ label: sections.length > 0 ? t("namedSets.allNamedSets") : null, items: otherSets });
        }
        return sections.map((section, si) => (
          <Box key={si} sx={{ mb: 2 }}>
            {section.label && (
              <Stack direction="row" alignItems="center" spacing={0.5} sx={{ mb: 1 }}>
                {section.icon && (() => { const SIcon = section.icon; return <SIcon sx={{ fontSize: 16, color: "text.secondary" }} />; })()}
                <Typography variant="caption" fontWeight={600} color="text.secondary" sx={{ textTransform: "uppercase", fontSize: 11 }}>
                  {section.label}
                </Typography>
              </Stack>
            )}
            <Stack spacing={1.5}>
              {section.items.map((ns: NamedSet) => {
          const isFav = favouriteIds.has(ns.id);
          return (
          <Card key={ns.id} variant="outlined" aria-disabled={setUnavailable(ns.id)}
            title={setUnavailable(ns.id) ? t("workingTarget.unavailable") : ""} sx={{opacity: setUnavailable(ns.id) ? 0.45 : 1}}>
            <CardContent sx={{ py: 1.5, "&:last-child": { pb: 1.5 } }}>
              <Box display="flex" alignItems="center" justifyContent="space-between">
                <Box display="flex" alignItems="center" gap={0.5}>
                  <Tooltip title={isFav ? t("namedSets.removeFromFavourites") : t("namedSets.addToFavourites")}>
                    <IconButton size="small" disabled={setUnavailable(ns.id)} onClick={() => toggleFavourite(ns.id)} sx={{ p: 0.25 }}>
                      {isFav ? <StarIcon sx={{ fontSize: 18, color: "#f9a825" }} /> : <StarBorderIcon sx={{ fontSize: 18, color: "text.secondary" }} />}
                    </IconButton>
                  </Tooltip>
                  <Box>
                  <Typography variant="subtitle2">
                    {ns.display_name || ns.name}
                  </Typography>
                  {ns.display_name && (
                    <Typography variant="caption" color="text.secondary" fontFamily="monospace">
                      {ns.name}
                    </Typography>
                  )}
                  </Box>
                </Box>
                <Box display="flex" alignItems="center" gap={0.5}>
                  <Chip
                    label={LIST_TYPE_LABELS[ns.list_type ?? "advanced_mdx"] ? t(LIST_TYPE_LABELS[ns.list_type ?? "advanced_mdx"]) : ns.list_type}
                    size="small"
                    variant="outlined"
                  />
                  <Chip
                    label={t(pathBadgeKey(ns.list_type))}
                    size="small"
                    variant="filled"
                    color={ns.list_type === "sql_fixed" ? "info" : "default"}
                    data-testid={`path-badge-${ns.id}`}
                  />
                  {ns.certification_status !== "draft" && (
                    <Chip
                      icon={ns.certification_status === "certified" ? <VerifiedIcon /> : undefined}
                      label={ns.certification_status}
                      size="small"
                      color={CERT_COLORS[ns.certification_status] ?? "default"}
                    />
                  )}
                  {ns.list_type === "sql_fixed" && needsSaveOrDeploy && (
                    <Tooltip title={t("namedSets.pendingDeploy")}>
                      <span tabIndex={0} role="img" aria-label={t("namedSets.pendingDeploy")} style={{ display: "inline-flex" }}>
                        <WarningAmberIcon
                          fontSize="small"
                          color="warning"
                          data-testid={`pending-deploy-${ns.id}`}
                        />
                      </span>
                    </Tooltip>
                  )}
                  {canEdit && (
                    <>
                      <Button size="small" startIcon={<EditIcon />} disabled={setUnavailable(ns.id)} title={setUnavailable(ns.id) ? t("workingTarget.unavailable") : ""} onClick={() => { if (!setUnavailable(ns.id)) openEdit(ns); }}>
                        {t("namedSets.edit")}
                      </Button>
                      <Button size="small" startIcon={<DeleteIcon />} disabled={setUnavailable(ns.id)} onClick={() => handleDelete(ns)}>
                        {t("namedSets.delete")}
                      </Button>
                    </>
                  )}
                </Box>
              </Box>
              {ns.description && (
                <Typography variant="body2" color="text.secondary" mt={0.5}>
                  <bdi>{ns.description}</bdi>
                </Typography>
              )}
              {ns.certification_status === "deprecated" && (
                <Alert severity="warning" sx={{ mt: 1, py: 0 }} icon={<BlockIcon fontSize="small" />}>
                  {t("namedSets.deprecatedMessage")}
                </Alert>
              )}
              {ns.display_folder && (
                <Typography variant="caption" color="text.secondary" mt={0.5} display="block">
                  {t("namedSets.folder", { folder: ns.display_folder })}
                </Typography>
              )}
            </CardContent>
          </Card>
          );
        })}
            </Stack>
          </Box>
        ));
      })()
      )}

      {/* ---- Tabbed Dialog ---- */}
      <Dialog open={dialogOpen} onClose={closeDialog} maxWidth="md" fullWidth>
        <DialogTitle sx={{ pb: 0.5 }}>
          <Box display="flex" alignItems="center" gap={1}>
            <span>
              {dialogMode === "create"
                ? (dialogKind === "tessallite" ? t("namedSets.addNamedList") : t("namedSets.addNamedSet"))
                : (dialogKind === "tessallite" ? t("namedSets.editNamedList") : t("namedSets.editNamedSet"))
              }
            </span>
            {dialogMode === "edit" && (
              <Chip
                label={dialogKind === "tessallite" ? t("namedSets.editingKindTessallite") : t("namedSets.editingKindMdx")}
                size="small"
                variant="outlined"
                color={dialogKind === "tessallite" ? "info" : "default"}
              />
            )}
          </Box>
        </DialogTitle>
        {/* Kind selector — only in create mode (edit infers from the existing list_type) */}
        {dialogMode === "create" && (
          <Box sx={{ px: 3, pb: 1 }}>
            <ToggleButtonGroup
              value={dialogKind}
              exclusive
              onChange={(_, v) => {
                if (!v) return;
                setDialogKind(v);
                setTessMemberError(null);
                setTessPasteError(null);
                setTessMemberInput("");
                setValidation(null);
                setPreviewData(null);
                if (v === "tessallite") {
                  setForm((prev) => ({ ...prev, list_type: "sql_fixed" as ListType }));
                } else {
                  setForm((prev) => ({ ...prev, list_type: "fixed" as ListType }));
                }
              }}
              size="small"
              aria-label={t("namedSets.kindSelectorLabel")}
              data-testid="dialog-kind-selector"
            >
              <ToggleButton value="mdx">{t("namedSets.kindMdx")}</ToggleButton>
              <ToggleButton value="tessallite">{t("namedSets.kindTessallite")}</ToggleButton>
            </ToggleButtonGroup>
          </Box>
        )}
        <Box sx={{ borderBottom: 1, borderColor: "divider", px: 3 }}>
          <Tabs value={dialogTab} onChange={(_, v) => setDialogTab(v as DialogTab)}>
            <Tab value="basics" label={t("namedSets.tabBasics")} />
            <Tab value="rule" label={t("namedSets.tabListRule")} />
            <Tab value="scope" label={t("namedSets.tabScope")} />
            <Tab value="preview" label={t("namedSets.tabPreview")} />
            <Tab value="history" label={t("namedSets.tabHistory")} disabled={dialogMode === "create"} icon={<HistoryIcon />} iconPosition="start" />
          </Tabs>
        </Box>
        <DialogContent dividers sx={{ minHeight: 340 }}>
          {error && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {error}
            </Alert>
          )}

          {/* Tab 1: Basics */}
          <Box sx={{ display: dialogTab === "basics" ? "block" : "none" }}>
            <TextField
              label={t("namedSets.name")}
              fullWidth
              margin="normal"
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              disabled={dialogMode === "edit"}
              placeholder={isTessallite ? "e.g. top_products" : t("namedSets.namePlaceholder")}
              error={form.name.length > 0 && (!nameValid || newNameInvalid)}
              helperText={
                form.name.length > 0 && newNameInvalid
                  ? t("namedSets.refNameInvalid")
                  : isTessallite && referenceNameReads
                    ? t("namedSets.refNameUsage", { name: form.name })
                    : undefined
              }
            />
            <TextField
              label={t("namedSets.displayName")}
              fullWidth
              margin="normal"
              value={form.display_name}
              onChange={(e) => setForm({ ...form, display_name: e.target.value })}
              placeholder={t("namedSets.displayNamePlaceholder")}
            />
            <TextField
              label={t("namedSets.descriptionLabel")}
              fullWidth
              margin="normal"
              multiline
              rows={2}
              value={form.description}
              onChange={(e) => setForm({ ...form, description: e.target.value })}
            />
            <TextField
              label={t("namedSets.displayFolder")}
              fullWidth
              margin="normal"
              value={form.display_folder}
              onChange={(e) => setForm({ ...form, display_folder: e.target.value })}
              placeholder={t("namedSets.displayFolderPlaceholder")}
            />
          </Box>

          {/* Tab 2: List Rule */}
          <Box sx={{ display: dialogTab === "rule" ? "block" : "none" }}>
            {/* MDX kind: show the list type selector and MDX builders */}
            {!isTessallite && (
              <>
                <TextField
                  select
                  label={t("namedSets.listType")}
                  fullWidth
                  margin="normal"
                  value={form.list_type}
                  onChange={(e) => setForm({ ...form, list_type: e.target.value as ListType })}
                >
                  {MDX_LIST_TYPE_OPTIONS.map((lt) => (
                    <MenuItem key={lt} value={lt}>
                      {t(`namedSets.listType.${lt}`)}
                    </MenuItem>
                  ))}
                </TextField>

                {/* Fixed Members Builder */}
                {form.list_type === "fixed" && (
                  <Box mt={2}>
                    <TextField
                      select
                      label={t("namedSets.dimension")}
                      fullWidth
                      margin="normal"
                      value={form.fixed_dimension}
                      onChange={(e) =>
                        setForm({ ...form, fixed_dimension: e.target.value, fixed_hierarchy: e.target.value })
                      }
                    >
                      <MenuItem value="">{t("namedSets.selectPlaceholder")}</MenuItem>
                      {dims.map((d: Dimension) => (
                        <MenuItem key={d.id} value={d.name} disabled={!availability.allows("dimension", d.id)} title={availability.reason("dimension", d.id) ?? ""}>
                          {d.display_name || d.name}
                        </MenuItem>
                      ))}
                    </TextField>
                    <Autocomplete
                      multiple
                      freeSolo
                      loading={membersLoading}
                      options={memberOptions}
                      value={form.fixed_members}
                      onChange={(_, newValue) =>
                        setForm({ ...form, fixed_members: newValue as string[] })
                      }
                      renderInput={(params) => (
                        <TextField
                          {...params}
                          label={t("namedSets.members")}
                          margin="normal"
                          placeholder={memberOptions.length ? t("namedSets.selectMembers") : t("namedSets.selectDimensionFirst")}
                          error={membersRowSecurityDenied}
                          helperText={
                            membersRowSecurityDenied
                              ? t("query.rowSecurityDeniedBody")
                              : membersTruncated
                                ? t("namedSets.membersTruncated")
                                : memberOptions.length
                                  ? t("namedSets.membersHelp")
                                  : t("namedSets.membersHelpSelectDim")
                          }
                        />
                      )}
                    />
                  </Box>
                )}

                {/* Top N Builder */}
                {form.list_type === "dynamic_top_n" && (
                  <Box mt={2}>
                    <TextField
                      select
                      label={t("namedSets.entity")}
                      fullWidth
                      margin="normal"
                      value={form.topn_entity}
                      onChange={(e) => setForm({ ...form, topn_entity: e.target.value })}
                    >
                      <MenuItem value="">{t("namedSets.selectPlaceholder")}</MenuItem>
                      {dims.map((d: Dimension) => (
                        <MenuItem key={d.id} value={d.name} disabled={!availability.allows("dimension", d.id)} title={availability.reason("dimension", d.id) ?? ""}>
                          {d.display_name || d.name}
                        </MenuItem>
                      ))}
                    </TextField>
                    <TextField
                      label={t("namedSets.count")}
                      type="number"
                      fullWidth
                      margin="normal"
                      value={form.topn_count}
                      onChange={(e) => setForm({ ...form, topn_count: e.target.value })}
                      inputProps={{ min: 1 }}
                    />
                    <TextField
                      label={t("namedSets.measure")}
                      fullWidth
                      margin="normal"
                      value={form.topn_measure}
                      onChange={(e) => setForm({ ...form, topn_measure: e.target.value })}
                      placeholder={t("namedSets.measurePlaceholder")}
                      helperText={t("namedSets.measureHelp")}
                    />
                    <ToggleButtonGroup
                      value={form.topn_direction}
                      exclusive
                      onChange={(_, v) => v && setForm({ ...form, topn_direction: v })}
                      size="small"
                      sx={{ mt: 1 }}
                    >
                      <ToggleButton value="top">{t("namedSets.topHighest")}</ToggleButton>
                      <ToggleButton value="bottom">{t("namedSets.bottomLowest")}</ToggleButton>
                    </ToggleButtonGroup>
                  </Box>
                )}

                {/* Filter Builder */}
                {form.list_type === "filtered" && (
                  <Box mt={2}>
                    <TextField
                      select
                      label={t("namedSets.entity")}
                      fullWidth
                      margin="normal"
                      value={form.filter_entity}
                      onChange={(e) => setForm({ ...form, filter_entity: e.target.value })}
                    >
                      <MenuItem value="">{t("namedSets.selectPlaceholder")}</MenuItem>
                      {dims.map((d: Dimension) => (
                        <MenuItem key={d.id} value={d.name} disabled={!availability.allows("dimension", d.id)} title={availability.reason("dimension", d.id) ?? ""}>
                          {d.display_name || d.name}
                        </MenuItem>
                      ))}
                    </TextField>
                    <ToggleButtonGroup
                      value={form.filter_logic}
                      exclusive
                      onChange={(_, v) => v && setForm({ ...form, filter_logic: v })}
                      size="small"
                      sx={{ mt: 1, mb: 1 }}
                    >
                      <ToggleButton value="AND">{t("namedSets.allConditions")}</ToggleButton>
                      <ToggleButton value="OR">{t("namedSets.anyCondition")}</ToggleButton>
                    </ToggleButtonGroup>
                    {form.filter_conditions.map((cond, idx) => (
                      <Box key={idx} display="flex" gap={1} alignItems="center" mt={1}>
                        <TextField
                          label={t("namedSets.measure")}
                          size="small"
                          value={cond.field}
                          onChange={(e) => updateCondition(idx, "field", e.target.value)}
                          sx={{ flex: 2 }}
                        />
                        <TextField
                          select
                          label={t("namedSets.operator")}
                          size="small"
                          value={cond.operator}
                          onChange={(e) => updateCondition(idx, "operator", e.target.value)}
                          sx={{ width: 80 }}
                        >
                          {FILTER_OPERATORS.map((o) => (
                            <MenuItem key={o.value} value={o.value}>
                              {o.label}
                            </MenuItem>
                          ))}
                        </TextField>
                        <TextField
                          label={t("namedSets.value")}
                          size="small"
                          value={cond.value}
                          onChange={(e) => updateCondition(idx, "value", e.target.value)}
                          sx={{ flex: 1 }}
                        />
                        <Button
                          size="small"
                          color="error"
                          onClick={() => removeCondition(idx)}
                          disabled={form.filter_conditions.length <= 1}
                        >
                          {t("namedSets.remove")}
                        </Button>
                      </Box>
                    ))}
                    <Button size="small" onClick={addCondition} sx={{ mt: 1 }}>
                      {t("namedSets.addCondition")}
                    </Button>
                  </Box>
                )}

                {/* Advanced MDX */}
                {form.list_type === "advanced_mdx" && (
                  <TextField
                    label={t("namedSets.mdxExpression")}
                    fullWidth
                    margin="normal"
                    multiline
                    rows={4}
                    value={form.expression}
                    onChange={(e) => setForm({ ...form, expression: e.target.value })}
                    placeholder={t("namedSets.mdxPlaceholder")}
                    helperText={t("namedSets.mdxHelp")}
                  />
                )}

                <Box mt={2}>
                  <Button
                    variant="outlined"
                    size="small"
                    onClick={handleValidate}
                  >
                    {t("namedSets.validate")}
                  </Button>
                  {validation && (
                    <Alert
                      severity={validation.is_valid ? "success" : "error"}
                      sx={{ mt: 1 }}
                    >
                      {validation.is_valid
                        ? t("namedSets.expressionValid")
                        : validation.errors.join("; ")}
                      {validation.explanation && (
                        <Typography variant="caption" display="block" mt={0.5}>
                          {validation.explanation}
                        </Typography>
                      )}
                      {validation.warnings.length > 0 && (
                        <Typography variant="caption" display="block" color="warning.main" mt={0.5}>
                          {t("namedSets.warnings", { warnings: validation.warnings.join("; ") })}
                        </Typography>
                      )}
                      {validation.estimated_cost_band && (
                        <Typography variant="caption" display="block" mt={0.5}>
                          {t("namedSets.estimatedCost", { cost: validation.estimated_cost_band })}
                        </Typography>
                      )}
                    </Alert>
                  )}
                </Box>
              </>
            )}

            {/* Tessallite Named List: definition type + member editor */}
            {isTessallite && (
              <Box mt={1} data-testid="tess-member-editor">
                {/* Definition type selector */}
                <TextField
                  select
                  label={t("namedSets.definitionType")}
                  fullWidth
                  margin="normal"
                  value={form.tess_definition_type}
                  onChange={(e) => {
                    const newType = e.target.value as TessDefinitionType;
                    // Bug-7950: clear ALL type-specific fields, not just members.
                    setForm((prev) => ({
                      ...prev,
                      tess_definition_type: newType,
                      tess_members: [],
                      tess_last_refreshed_at: null,
                      tess_column_id: "",
                      topn_entity: "",
                      topn_count: "10",
                      topn_measure: "",
                      topn_direction: "top",
                      filter_entity: "",
                      filter_conditions: [{ field: "", operator: ">", value: "" }],
                      filter_logic: "AND",
                      tess_sql_query: "",
                    }));
                    setTessMemberError(null);
                    setRefreshError(null);
                    setRefreshRequiresDeploy(false);
                  }}
                  data-testid="tess-definition-type"
                >
                  <MenuItem value="fixedMembers">{t("namedSets.defTypeFixed")}</MenuItem>
                  <MenuItem value="topN">{t("namedSets.defTypeTopN")}</MenuItem>
                  <MenuItem value="filter">{t("namedSets.defTypeFilter")}</MenuItem>
                  <MenuItem value="sql_query">{t("namedSets.defTypeSqlQuery")}</MenuItem>
                </TextField>

                {/* Data type selector (all definition types) */}
                <TextField
                  select
                  label={t("namedSets.dataType")}
                  fullWidth
                  margin="normal"
                  value={form.tess_data_type}
                  onChange={(e) => {
                    const newType = e.target.value as "string" | "number";
                    setForm({ ...form, tess_data_type: newType, tess_members: [] });
                    setTessMemberError(null);
                    setTessMemberInput("");
                  }}
                >
                  <MenuItem value="string">{t("namedSets.dataTypeString")}</MenuItem>
                  <MenuItem value="number">{t("namedSets.dataTypeNumber")}</MenuItem>
                </TextField>

                {/* --- fixedMembers: dimension selector + manual entry --- */}
                {form.tess_definition_type === "fixedMembers" && (
                  <>
                    <TextField
                      select
                      label={t("namedSets.selectDimension")}
                      fullWidth
                      margin="normal"
                      value={form.tess_dimension}
                      onChange={(e) => {
                        const dim = dims.find((d: Dimension) => d.name === e.target.value);
                        setForm({
                          ...form,
                          tess_dimension: e.target.value,
                          tess_column_id: dim?.source_column_id ?? "",
                        });
                      }}
                    >
                      <MenuItem value="">{t("namedSets.selectPlaceholder")}</MenuItem>
                      {dims.map((d: Dimension) => (
                        <MenuItem key={d.id} value={d.name} disabled={!availability.allows("dimension", d.id)} title={availability.reason("dimension", d.id) ?? ""}>
                          {d.display_name || d.name}
                        </MenuItem>
                      ))}
                    </TextField>

                    <Typography
                      variant="body2"
                      color={form.tess_members.length >= namedSetsApi._cachedMemberCap ? "error" : "text.secondary"}
                      sx={{ mt: 1, mb: 1 }}
                      data-testid="tess-member-count"
                    >
                      {t("namedSets.memberEditorCount", {
                        count: String(form.tess_members.length),
                        cap: String(namedSetsApi._cachedMemberCap),
                      })}
                    </Typography>

                    <Box display="flex" gap={1} alignItems="flex-start">
                      <TextField
                        label={t("namedSets.memberEditorManualLabel")}
                        placeholder={t("namedSets.memberEditorManualPlaceholder")}
                        size="small"
                        value={tessMemberInput}
                        onChange={(e) => { setTessMemberInput(e.target.value); setTessMemberError(null); }}
                        onKeyDown={handleTessMemberKeyDown}
                        error={Boolean(tessMemberError)}
                        helperText={tessMemberError ?? undefined}
                        sx={{ flex: 1 }}
                        inputProps={{ "data-testid": "tess-member-input" }}
                      />
                      <Button
                        variant="outlined"
                        size="small"
                        onClick={handleTessMemberAdd}
                        disabled={form.tess_data_type === "number" ? !tessMemberInput.trim() : !tessMemberInput}
                        sx={{ mt: 0.5 }}
                      >
                        {t("namedSets.memberEditorAddButton")}
                      </Button>
                      {form.tess_data_type === "string" && (
                        <Button size="small" onClick={() => setTessMemberError(addTessMember(""))}>
                          {t("namedSets.addEmptyMember")}
                        </Button>
                      )}
                      <Button size="small" onClick={() => setTessMemberError(addTessMember(null))}>
                        {t("namedSets.addNullMember")}
                      </Button>
                    </Box>

                    <TextField
                      label={t("namedSets.memberEditorPasteLabel")}
                      placeholder={t("namedSets.memberEditorPastePlaceholder")}
                      fullWidth
                      margin="normal"
                      multiline
                      rows={3}
                      value={tessPasteInput}
                      onChange={(e) => { setTessPasteInput(e.target.value); setTessPasteError(null); }}
                      inputProps={{ "data-testid": "tess-paste-input" }}
                    />
                    <Button
                      variant="outlined"
                      size="small"
                      onClick={handleTessPasteImport}
                      disabled={!tessPasteInput.trim()}
                    >
                      {t("namedSets.memberEditorPasteButton")}
                    </Button>
                    {tessPasteError && (
                      <Alert severity="warning" sx={{ mt: 1 }} onClose={() => setTessPasteError(null)} data-testid="tess-paste-error">
                        {tessPasteError}
                      </Alert>
                    )}

                    {form.tess_members.length > 0 && (
                      <Box display="flex" justifyContent="flex-end" sx={{ mt: 1 }}>
                        <Button
                          size="small"
                          color="error"
                          variant="text"
                          onClick={() => {
                            setForm((prev) => ({ ...prev, tess_members: [] }));
                            setTessMemberError(null);
                          }}
                          data-testid="tess-clear-all"
                        >
                          {t("namedSets.memberEditorClearAll")}
                        </Button>
                      </Box>
                    )}
                    {form.tess_members.length > 0 && (
                      <List dense sx={{ maxHeight: 200, overflow: "auto" }} data-testid="tess-member-list">
                        {form.tess_members.map((member, idx) => (
                          <ListItem
                            key={idx}
                            secondaryAction={
                              <IconButton
                                edge="end"
                                size="small"
                                onClick={() => removeTessMember(idx)}
                                aria-label={t("namedSets.remove")}
                              >
                                <DeleteIcon fontSize="small" />
                              </IconButton>
                            }
                          >
                            <ListItemText
                              primary={memberCaption(member)}
                              primaryTypographyProps={{ variant: "body2", fontFamily: "monospace" }}
                            />
                          </ListItem>
                        ))}
                      </List>
                    )}
                  </>
                )}

                {/* --- topN builder --- */}
                {form.tess_definition_type === "topN" && (
                  <>
                    <TextField
                      select
                      label={t("namedSets.selectDimension")}
                      fullWidth
                      margin="normal"
                      value={form.topn_entity}
                      onChange={(e) => setForm({ ...form, topn_entity: e.target.value })}
                    >
                      <MenuItem value="">{t("namedSets.selectPlaceholder")}</MenuItem>
                      {dims.map((d: Dimension) => (
                        <MenuItem key={d.id} value={d.name} disabled={!availability.allows("dimension", d.id)} title={availability.reason("dimension", d.id) ?? ""}>
                          {d.display_name || d.name}
                        </MenuItem>
                      ))}
                    </TextField>
                    <TextField
                      label={t("namedSets.measure")}
                      fullWidth
                      margin="normal"
                      value={form.topn_measure}
                      onChange={(e) => setForm({ ...form, topn_measure: e.target.value })}
                      placeholder={t("namedSets.measurePlaceholder")}
                    />
                    <Box display="flex" gap={2} mt={1}>
                      <TextField
                        label={t("namedSets.count")}
                        type="number"
                        value={form.topn_count}
                        onChange={(e) => setForm({ ...form, topn_count: e.target.value })}
                        inputProps={{ min: 1 }}
                        sx={{ width: 120 }}
                      />
                      <TextField
                        select
                        label={t("namedSets.direction")}
                        value={form.topn_direction}
                        onChange={(e) => setForm({ ...form, topn_direction: e.target.value as "top" | "bottom" })}
                        sx={{ width: 140 }}
                      >
                        <MenuItem value="top">{t("namedSets.directionTop")}</MenuItem>
                        <MenuItem value="bottom">{t("namedSets.directionBottom")}</MenuItem>
                      </TextField>
                    </Box>
                  </>
                )}

                {/* --- filter builder --- */}
                {form.tess_definition_type === "filter" && (
                  <>
                    <TextField
                      select
                      label={t("namedSets.selectDimension")}
                      fullWidth
                      margin="normal"
                      value={form.filter_entity}
                      onChange={(e) => setForm({ ...form, filter_entity: e.target.value })}
                    >
                      <MenuItem value="">{t("namedSets.selectPlaceholder")}</MenuItem>
                      {dims.map((d: Dimension) => (
                        <MenuItem key={d.id} value={d.name} disabled={!availability.allows("dimension", d.id)} title={availability.reason("dimension", d.id) ?? ""}>
                          {d.display_name || d.name}
                        </MenuItem>
                      ))}
                    </TextField>
                    <TextField
                      select
                      label={t("namedSets.filterLogic")}
                      value={form.filter_logic}
                      onChange={(e) => setForm({ ...form, filter_logic: e.target.value as "AND" | "OR" })}
                      margin="normal"
                      sx={{ width: 120 }}
                    >
                      <MenuItem value="AND">AND</MenuItem>
                      <MenuItem value="OR">OR</MenuItem>
                    </TextField>
                    {form.filter_conditions.map((cond, ci) => (
                      <Box key={ci} display="flex" gap={1} alignItems="center" mt={1}>
                        <TextField
                          label={t("namedSets.conditionField")}
                          size="small"
                          value={cond.field}
                          onChange={(e) => {
                            const updated = [...form.filter_conditions];
                            updated[ci] = { ...cond, field: e.target.value };
                            setForm({ ...form, filter_conditions: updated });
                          }}
                          sx={{ flex: 1 }}
                        />
                        <TextField
                          select
                          size="small"
                          value={cond.operator}
                          onChange={(e) => {
                            const updated = [...form.filter_conditions];
                            updated[ci] = { ...cond, operator: e.target.value };
                            setForm({ ...form, filter_conditions: updated });
                          }}
                          sx={{ width: 80 }}
                        >
                          {FILTER_OPERATORS.map((op) => (
                            <MenuItem key={op.value} value={op.value}>{op.label}</MenuItem>
                          ))}
                        </TextField>
                        <TextField
                          label={t("namedSets.conditionValue")}
                          size="small"
                          value={cond.value}
                          onChange={(e) => {
                            const updated = [...form.filter_conditions];
                            updated[ci] = { ...cond, value: e.target.value };
                            setForm({ ...form, filter_conditions: updated });
                          }}
                          sx={{ flex: 1 }}
                        />
                        <IconButton
                          size="small"
                          onClick={() => {
                            const updated = form.filter_conditions.filter((_, i) => i !== ci);
                            setForm({ ...form, filter_conditions: updated.length ? updated : [{ field: "", operator: ">", value: "" }] });
                          }}
                        >
                          <DeleteIcon fontSize="small" />
                        </IconButton>
                      </Box>
                    ))}
                    <Button
                      size="small"
                      variant="text"
                      onClick={() => setForm({ ...form, filter_conditions: [...form.filter_conditions, { field: "", operator: ">", value: "" }] })}
                      sx={{ mt: 1 }}
                    >
                      {t("namedSets.addCondition")}
                    </Button>
                  </>
                )}

                {/* --- sql_query builder --- */}
                {form.tess_definition_type === "sql_query" && (
                  <>
                    <TextField
                      label={t("namedSets.sqlQueryLabel")}
                      fullWidth
                      margin="normal"
                      multiline
                      rows={5}
                      value={form.tess_sql_query}
                      onChange={(e) => setForm({ ...form, tess_sql_query: e.target.value })}
                      placeholder={t("namedSets.sqlQueryPlaceholder")}
                      helperText={t("namedSets.sqlQueryHelp")}
                      inputProps={{ style: { fontFamily: "monospace" }, "data-testid": "tess-sql-query" }}
                    />
                  </>
                )}

                {/* --- Refresh button + status (dynamic types only, edit mode) --- */}
                {isDynamicTess && (
                  <Box mt={2}>
                    {dialogMode === "edit" && (
                      <Alert
                        severity={refreshRequiresDeploy ? "success" : "info"}
                        sx={{ mb: 1 }}
                        data-testid="tess-refresh-deploy-notice"
                      >
                        {t(refreshRequiresDeploy
                          ? "namedSets.refreshDeployRequired"
                          : "namedSets.refreshDraftHint")}
                      </Alert>
                    )}
                    {dialogMode === "edit" && editId && (
                      <Box display="flex" alignItems="center" gap={2}>
                        <Tooltip
                          title={formDirty ? t("namedSets.refreshDirtyTooltip") : ""}
                          placement="top"
                        >
                          <span>
                            <Button
                              variant="contained"
                              size="small"
                              startIcon={refreshLoading ? <CircularProgress size={16} /> : <RefreshIcon />}
                              onClick={handleRefresh}
                              disabled={availability.scoped || refreshLoading || formDirty || !working.ready || !!editId && setUnavailable(editId)}
                              title={availability.scoped ? t("workingScope.sharedArtifact") : undefined}
                              data-testid="tess-refresh-btn"
                            >
                              {t("namedSets.refreshButton")}
                            </Button>
                          </span>
                        </Tooltip>
                        <Typography
                          variant="caption"
                          color="text.secondary"
                          data-testid="tess-last-refreshed"
                        >
                          {form.tess_last_refreshed_at
                            ? t("namedSets.lastRefreshed", { time: formatDateTime(form.tess_last_refreshed_at) })
                            : t("namedSets.neverRefreshed")}
                        </Typography>
                      </Box>
                    )}
                    {dialogMode === "create" && (
                      <Alert severity="info" sx={{ mt: 1 }}>
                        {t("namedSets.saveToRefresh")}
                      </Alert>
                    )}
                    {refreshError && (
                      <Alert severity="error" sx={{ mt: 1 }} onClose={() => setRefreshError(null)}>
                        {refreshError}
                      </Alert>
                    )}

                    {/* A previous refresh timestamp does not describe this user's members. */}
                    {refreshedMembers.length === 0 && dialogMode === "edit" && !refreshLoading
                      && (!form.tess_last_refreshed_at || refreshRequiresDeploy) && (
                      <Alert severity="warning" sx={{ mt: 1 }} data-testid="tess-empty-dynamic">
                        {form.tess_last_refreshed_at
                          ? t("namedSets.zeroRowRefreshWarning")
                          : t("namedSets.emptyDynamicWarning")}
                      </Alert>
                    )}

                    {/* Computed members display (read-only) */}
                    {savedRule && refreshedMembers.length > 0 && (
                      <>
                        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                          {t("namedSets.computedMembersCount", { count: refreshedMembers.length })}
                        </Typography>
                        <List dense sx={{ maxHeight: 200, overflow: "auto", bgcolor: "action.hover", borderRadius: 1, mt: 0.5 }} data-testid="tess-computed-members">
                          {refreshedMembers.map((member, idx) => (
                            <ListItem key={idx} dense>
                              <ListItemText
                                primary={memberCaption(member)}
                                primaryTypographyProps={{ variant: "body2", fontFamily: "monospace" }}
                              />
                            </ListItem>
                          ))}
                        </List>
                      </>
                    )}
                  </Box>
                )}
              </Box>
            )}
          </Box>

          {/* Tab 3: Scope & Governance */}
          <Box sx={{ display: dialogTab === "scope" ? "block" : "none" }}>
            {/* Bug-7258 (owner decision 2026-09-30): no scope choice. Every named
                set is modeller-defined on the server, so it is published to
                clients as Global (MDSCHEMA_SETS SCOPE = 1). */}
            {/* Dimensions field is an MDX concept; hide for Tessallite lists */}
            {!isTessallite && (
              <TextField
                label={t("namedSets.dimensions")}
                fullWidth
                margin="normal"
                value={form.dimensions}
                onChange={(e) => setForm({ ...form, dimensions: e.target.value })}
                placeholder={t("namedSets.dimensionsPlaceholder")}
                helperText={t("namedSets.dimensionsHelp")}
              />
            )}
            <TextField
              select
              label={t("namedSets.certificationStatus")}
              fullWidth
              margin="normal"
              value={form.certification_status}
              onChange={(e) => setForm({ ...form, certification_status: e.target.value })}
              helperText={!isAdmin ? t("namedSets.certificationHelp") : undefined}
            >
              <MenuItem value="draft" disabled={editId !== null && editFormSnapshotRef.current?.certification_status !== "draft"}>
                {t("namedSets.certStatus.draft")}
              </MenuItem>
              <MenuItem value="shared">{t("namedSets.certStatus.shared")}</MenuItem>
              {isAdmin && <MenuItem value="certified">{t("namedSets.certStatus.certified")}</MenuItem>}
              {isAdmin && <MenuItem value="deprecated">{t("namedSets.certStatus.deprecated")}</MenuItem>}
            </TextField>
            {canWithdrawCertification && editId && (
              <Button
                color="warning"
                variant="outlined"
                disabled={isPending || certifyMut.isPending || deprecateMut.isPending || revertMut.isPending || setUnavailable(editId)}
                onClick={() => handleWithdrawCertification(editId)}
              >
                {t("namedSets.withdrawCertification")}
              </Button>
            )}
            {withdrawMut.isSuccess && withdrawMut.variables?.key === working.contextKey && (
              <Alert severity="success" sx={{ mt: 1 }}>{t("namedSets.certificationWithdrawn")}</Alert>
            )}
          </Box>

          {/* Tab 4: Preview */}
          <Box sx={{ display: dialogTab === "preview" ? "block" : "none" }}>
            {/* Tessallite Named List preview: IN fragment + usage snippet */}
            {isTessallite ? (
              <Box data-testid="tess-preview">
                {isDynamicTess && !savedRule && (
                  <Alert severity="info">{t("namedSets.saveToPreview")}</Alert>
                )}
                {isDynamicTess && calculatedPreview.isFetching && <CircularProgress size={16} />}
                {isDynamicTess && savedRule && calculatedPreview.isError && (
                  <Alert severity="error">{t("namedSets.previewUnavailable")}</Alert>
                )}
                {calculatedResult?.warnings?.map(warning => (
                  <Alert key={warning} severity="warning">{warning}</Alert>
                ))}
                {isDynamicTess && form.tess_data_type === "number" && !numericMembers && (
                  <Alert severity="warning">{t("namedSets.previewNonNumeric")}</Alert>
                )}
                {previewCount !== undefined && !calculatedResult?.warnings?.length && (
                  <Typography variant="subtitle2" mb={1}>
                    {t("namedSets.previewMemberCount", { count: previewCount })}
                  </Typography>
                )}

                {tessInFragment && (
                  <Box sx={{ mb: 2 }}>
                    <Typography variant="caption" fontWeight={600} display="block" mb={0.5}>
                      {t("namedSets.previewInFragment")}
                    </Typography>
                    <Box
                      sx={{
                        p: 1.5,
                        bgcolor: "grey.50",
                        borderRadius: 1,
                        border: "1px solid",
                        borderColor: "divider",
                        fontFamily: "monospace",
                        fontSize: 13,
                        overflowX: "auto",
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-all",
                      }}
                      data-testid="tess-in-fragment"
                    >
                      {tessInFragment}
                    </Box>
                  </Box>
                )}

                {previewMembers.includes(null) && (
                  <List dense>
                    {previewMembers.map((member, idx) => (
                      <ListItem key={idx}>
                        <ListItemText primary={memberCaption(member)} />
                      </ListItem>
                    ))}
                  </List>
                )}

                {tessUsageSnippet && (
                  <Box sx={{ mb: 2 }}>
                    <Typography variant="caption" fontWeight={600} display="block" mb={0.5}>
                      {t("namedSets.previewUsageSnippet")}
                    </Typography>
                    <Box display="flex" alignItems="center" gap={1}>
                      <Box
                        sx={{
                          p: 1.5,
                          bgcolor: "grey.50",
                          borderRadius: 1,
                          border: "1px solid",
                          borderColor: "divider",
                          fontFamily: "monospace",
                          fontSize: 13,
                          flex: 1,
                        }}
                        data-testid="tess-usage-snippet"
                      >
                        {tessUsageSnippet}
                      </Box>
                      <Tooltip title={copyFeedback ? t("namedSets.previewCopied") : t("namedSets.previewCopy")}>
                        <IconButton
                          size="small"
                          onClick={() => handleCopyToClipboard(tessUsageSnippet)}
                        >
                          <ContentCopyIcon fontSize="small" />
                        </IconButton>
                      </Tooltip>
                    </Box>
                  </Box>
                )}

                {previewCount === 0 && !calculatedResult?.warnings?.length && (
                  <Typography variant="body2" color="text.secondary">
                    {t("namedSets.noPreviewData")}
                  </Typography>
                )}
              </Box>
            ) : (
              /* MDX preview: existing server-side preview */
              <>
                <Box display="flex" alignItems="center" gap={1} mb={2}>
                  <Button
                    variant="outlined"
                    startIcon={<PreviewIcon />}
                    onClick={handlePreview}
                    disabled={previewLoading || !working.ready || !!editId && setUnavailable(editId)}
                  >
                    {previewLoading ? <CircularProgress size={16} /> : t("namedSets.refreshPreview")}
                  </Button>
                  {previewData?.explanation && (
                    <Typography variant="body2" color="text.secondary">
                      {previewData.explanation}
                    </Typography>
                  )}
                </Box>
                {previewData?.warnings && previewData.warnings.length > 0 && (
                  <Typography variant="caption" color="warning.main" mb={1} display="block">
                    {t("namedSets.warnings", { warnings: previewData.warnings.join("; ") })}
                  </Typography>
                )}
                {previewError && <Alert severity="error">{previewError}</Alert>}
                {previewData && previewData.items.length > 0 ? (
                  <>
                    <Table size="small">
                      <TableHead>
                        <TableRow>
                          <TableCell>{t("namedSets.previewNumber")}</TableCell>
                          <TableCell>{t("namedSets.previewMember")}</TableCell>
                          <TableCell>{t("namedSets.previewKey")}</TableCell>
                        </TableRow>
                      </TableHead>
                      <TableBody>
                        {previewData.items.map((item) => (
                          <TableRow key={item.ordinal}>
                            <TableCell>{item.ordinal}</TableCell>
                            <TableCell>{item.caption}</TableCell>
                            <TableCell>
                              <Typography variant="caption" fontFamily="monospace">
                                {item.key}
                              </Typography>
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                    {previewData.truncated && (
                      <Typography variant="caption" color="warning.main" mt={1} display="block">
                        {t("namedSets.truncated")}
                      </Typography>
                    )}
                    <Typography variant="caption" color="text.secondary" mt={0.5} display="block">
                      {t("namedSets.total", { count: String(previewData.total_count) })}
                    </Typography>
                  </>
                ) : (
                  !previewLoading && !previewError && !previewData?.warnings?.length && (
                    <Typography variant="body2" color="text.secondary">
                      {t("namedSets.noPreviewData")}
                    </Typography>
                  )
                )}
              </>
            )}
          </Box>

          {/* Tab 5: History */}
          <Box sx={{ display: dialogTab === "history" ? "block" : "none" }}>
            {editId && (form.certification_status === "shared" || form.certification_status === "certified") && (
              <EntityImpactSummary
                entityType="named_set"
                entityId={editId}
                entityName={form.display_name || form.name}
                projectId={projectId}
                modelId={modelId}
              />
            )}
            {isAdmin && editId && editedSet && (
              <Box display="flex" gap={1} mb={2} flexWrap="wrap">
                {publicationStatus !== "certified" && (
                  <Button
                    variant="outlined"
                    color="success"
                    size="small"
                    startIcon={<VerifiedIcon />}
                    disabled={certifyMut.isPending || withdrawMut.isPending || setUnavailable(editId)}
                    onClick={() => editId && certifyMut.mutate(editId)}
                  >
                    {certifyMut.isPending ? <CircularProgress size={14} /> : t("namedSets.certify")}
                  </Button>
                )}
                {publicationStatus !== "deprecated" && (
                  <Box display="flex" gap={1} alignItems="center">
                    <Button
                      variant="outlined"
                      color="warning"
                      size="small"
                      startIcon={<BlockIcon />}
                      disabled={deprecateMut.isPending || withdrawMut.isPending || setUnavailable(editId)}
                      onClick={() =>
                        editId &&
                        deprecateMut.mutate({
                          id: editId,
                          replacementId: deprecateReplacementId || undefined,
                        })
                      }
                    >
                      {deprecateMut.isPending ? <CircularProgress size={14} /> : t("namedSets.deprecate")}
                    </Button>
                    <TextField
                      select
                      size="small"
                      label={t("namedSets.replacement")}
                      value={deprecateReplacementId}
                      onChange={(e) => setDeprecateReplacementId(e.target.value)}
                      sx={{ minWidth: 180 }}
                    >
                      <MenuItem value="">{t("namedSets.replacementNone")}</MenuItem>
                      {sets
                        .filter((s: NamedSet) => s.id !== editId)
                        .map((s: NamedSet) => (
                          <MenuItem key={s.id} value={s.id}>
                            {s.display_name || s.name}
                          </MenuItem>
                        ))}
                    </TextField>
                  </Box>
                )}
              </Box>
            )}
            {!isAdmin && editId && form.certification_status !== "shared" && form.certification_status !== "certified" && canEdit && (
              <Alert severity="info" sx={{ mb: 2 }}>
                {t("namedSets.certificationRequest")}
              </Alert>
            )}
            <Typography variant="subtitle2" mb={1}>
              {t("namedSets.versionHistory")}
            </Typography>
            {versionsLoading && <CircularProgress size={20} />}
            {!versionsLoading && versions.length === 0 && (
              <Typography variant="body2" color="text.secondary">
                {t("namedSets.noVersionHistory")}
              </Typography>
            )}
            {versions.length > 0 && (
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>{t("namedSets.historyVersion")}</TableCell>
                    <TableCell>{t("namedSets.historyChangedBy")}</TableCell>
                    <TableCell>{t("namedSets.historyDate")}</TableCell>
                    <TableCell>{t("namedSets.historySummary")}</TableCell>
                    <TableCell />
                  </TableRow>
                </TableHead>
                <TableBody>
                  {versions.map((v) => (
                    <TableRow key={v.id}>
                      <TableCell>{v.version_number}</TableCell>
                      <TableCell>{v.changed_by ?? t("common.na")}</TableCell>
                      <TableCell>
                        <Tooltip title={v.changed_at}>
                          <span>{formatDate(v.changed_at)}</span>
                        </Tooltip>
                      </TableCell>
                      <TableCell>{v.change_summary ?? t("common.na")}</TableCell>
                      <TableCell>
                        {canEdit && (
                          <Button
                            size="small"
                            startIcon={<RestoreIcon />}
                            disabled={revertMut.isPending || withdrawMut.isPending || !!editId && setUnavailable(editId)}
                            onClick={() =>
                              editId &&
                              revertMut.mutate({
                                id: editId,
                                versionNumber: v.version_number,
                              })
                            }
                          >
                            {t("namedSets.revert")}
                          </Button>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </Box>
        </DialogContent>
        <DialogActions>
          <Button onClick={closeDialog}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            disabled={isPending || !nameValid || !hasRule || !availability.ready || !!editId && setUnavailable(editId)}
            onClick={handleSave}
            sx={{ display: dialogTab === "history" ? "none" : undefined }}
          >
            {isPending ? <CircularProgress size={16} /> : dialogMode === "create" ? t("namedSets.create") : t("namedSets.update")}
          </Button>
        </DialogActions>
      </Dialog>

      {canEdit && <NamedQueryEditor
        open={nqEditorOpen}
        mode={nqEditorMode}
        initial={nqEditorInitial}
        projectId={projectId}
        modelId={modelId}
        canEdit={canEdit}
        scope={working.scope}
        scopeReady={nqScopeReady}
        disabledReason={nqEditorInitial && nqUnavailable(nqEditorInitial.id) ? t("workingTarget.unavailable") : undefined}
        needsSaveOrDeploy={needsSaveOrDeploy}
        onClose={closeNqEditor}
      />}

      <TemplateGalleryDialog
        open={templateGalleryOpen}
        onClose={() => setTemplateGalleryOpen(false)}
        entityType="named_set"
        fields={templateFields}
        onApplyNamedSet={applyNamedSetTemplate}
      />
    </Box>
  );
}
