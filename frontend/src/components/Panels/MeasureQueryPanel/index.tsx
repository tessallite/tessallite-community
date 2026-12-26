/**
 * MeasureQueryPanel — Phase 6.B pivot surface.
 *
 * Supports ordered multi-dimension nesting on rows and columns (up to
 * configured row and column limits). SQL is auto-synthesised and
 * routed through the query-router; cells are client-pivoted, capped by
 * the configured cell limit. Cell clicks open the drill-through drawer.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Chip,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  Switch,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import BookmarkIcon from "@mui/icons-material/Bookmark";
import BookmarkBorderIcon from "@mui/icons-material/BookmarkBorder";
import LinkIcon from "@mui/icons-material/Link";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import SaveIcon from "@mui/icons-material/Save";
import TableViewIcon from "@mui/icons-material/TableView";
import { ui } from "../../../theme/tokens";
import { rowSecurityDeniedAll } from "../../../utils/rowSecurity";
import { buildPivotViewConfig, parsePivotSort, parsePivotViewSortConfig, PIVOT_VIEW_CONFIG_VERSION, queryRouterApiClient, savedQueriesApi, pivotViewsApi, scratchpadApi, glossaryApi } from "../../../api/client";
import type { MeasureGlossaryInfo } from "./controls/MeasureInfoPopover";
import type { PivotSort, PivotView } from "../../../api/client";
import { useBuilderWorkingScope, useCompositeOperandDiscovery, useDimensions, useFieldCompatibility, useHierarchiesWithLevels, useMeasures, useSavedLibraryScope, useTargetAvailability } from "../../../api/hooks";
import { useBuilderStore } from "../../../store/builderStore";
import { useModelTranslations, translatedName } from "../../../hooks/useModelTranslations";
import type {
  Dimension,
  DrillableHierarchy,
  DrillThroughFilter,
  DrillThroughResponse,
  ExecuteResponse,
  HierarchyPathEntry,
  Measure,
  MeasureFormatToken,
} from "../../../api/types";
import PersonaPicker from "../../Persona/PersonaPicker";
import ModelPersonaPickers from "../../Persona/ModelPersonaPickers";
import PickerBar from "./controls/PickerBar";
import FreshnessIndicator from "./controls/FreshnessIndicator";
import SlicerBar from "./controls/SlicerBar";
import PivotGrid, { type ConditionalFormat, type EmptyCellMode } from "./grid/PivotGrid";
import { resolvePivotSort, restorePivotSort, sortedPivotRows } from "./grid/sortState";
import { checkDrillIdentity, drillAccessChanged, drillModelChanged, DRILL_DEFAULT_SIZE } from "@tessallite/shared-ui/utils/drillPages";
import { useDrillPages } from "./drawer/useDrillPages";
import { exportDrillCsv } from "./drawer/drillCsv";
import DrillThroughPanel, {
  type DrillPageSize,
} from "./drawer/DrillThroughPanel";
import CalcDrillThroughDrawer from "./drawer/CalcDrillThroughDrawer";
import ExportMenu from "./export/ExportMenu";
import { activeSlicers, buildPivotSql, NumericSlicerRangeError } from "./sql";
import { computePivot, evaluatePivotCompatibility, pivotQueryKey } from "./pivot";
import { routeLabel, routeReason, routeStyle } from "@tessallite/shared-ui/utils/routePresentation";
import { computeTotals, NOT_ADDITIVE, TOTAL_FAILED, type TotalsModel } from "./totals";
import {
  needsServerSubtotals,
  grainSpecsFor,
  buildGrainSql,
  assembleServerTotals,
  isUndefinedAtGrain,
  createRequestLimiter,
  TOTALS_REQUEST_LIMIT,
  type GrainSpec,
  type GrainAnswer,
} from "./subtotalRequery";
import {
  aggregationFixedByModel,
  buildColumnMeasures,
  recoverLegacySelections,
  recordCountMeasure,
  RECORD_COUNT_ID,
  type MeasureSel,
  type PivotColumnMeasure,
} from "./measureColumns";
import { parseExactDecimal } from "../../../utils/exactDecimal";
import type { CellCoord, DrillContext, ExecutedPivotQuery, PivotModel, Slicer } from "./types";
import {
  buildDrillInvocation,
  buildInitialGroupingLevels as createInitialGroupingLevels,
  buildSlicerFilters,
  drillMember,
} from "./drillRequest";
import { getSystemDefaults, type BrowserDefaults } from "../../../api/systemDefaults";
import UnsavedDeployWarning from "../../Builder/UnsavedDeployWarning";
import { useT } from "../../../i18n";
import PivotErrorAlert from "./PivotErrorAlert";
import { toPivotError, type PivotPanelError } from "./pivotErrors";
import {
  decodeSlicers,
  decodeConditionalFormat,
  decodeMeasureSelections,
  decodeEmptyCellMode,
  decodeBool,
} from "./pivotConfigDecode";
import { isCalculatedMeasure, isTimeVariantMeasure } from "@tessallite/shared-ui/utils/measureKind";

// Derive the ordered measure selections a saved view represents. New views
// store the authoritative ``config.measureSelections``; legacy views only have
// ``measure_id`` + ``extraMeasureIds`` + ``measureAggOverrides``. Both load
// (handleLoadView) and publish (handleToggleShare) go through this so their
// scratchpad/unresolved-measure detection uses identical selection derivation
// (Bug-6424).
function selectionsFromView(view: PivotView): MeasureSel[] {
  const cfg = view.config ?? {};
  // Bug-8161 (review B2): a malformed persisted config must not crash the loader
  // — buildColumnMeasures dereferences ``sel.measureId``, so a null/scalar entry
  // would throw. Sanitize every derivation path here rather than casting blindly.
  if ("measureSelections" in cfg && Array.isArray(cfg.measureSelections)) {
    return decodeMeasureSelections(cfg.measureSelections).value;
  }
  const extraIds =
    "extraMeasureIds" in cfg && Array.isArray(cfg.extraMeasureIds)
      ? (cfg.extraMeasureIds as unknown[]).filter((x): x is string => typeof x === "string")
      : [];
  const allIds = view.measure_id ? [view.measure_id, ...extraIds] : extraIds;
  const ao =
    "measureAggOverrides" in cfg &&
    cfg.measureAggOverrides &&
    typeof cfg.measureAggOverrides === "object" &&
    !Array.isArray(cfg.measureAggOverrides)
      ? (cfg.measureAggOverrides as Record<string, unknown>)
      : {};
  return decodeMeasureSelections(allIds.map((id) => ({
    measureId: id,
    agg: typeof ao[id] === "string" ? (ao[id] as string) : "",
  }))).value;
}

function pivotCellCount(pivot: PivotModel, query: ExecutedPivotQuery) {
  return pivot.rowKeys.length * pivot.colKeys.length * query.measures.length;
}
type GrainAnswers = Map<string, Map<GrainSpec["id"], GrainAnswer>>;

export default function MeasureQueryPanel() {
  const t = useT();
  const defaults = getSystemDefaults();
  if (!defaults) return <Alert severity="warning">{t("pivot.limitsUnavailable")}</Alert>;
  return <ConfiguredPivot {...defaults} />;
}

function ConfiguredPivot({ pivotMaxCells, pivotMaxRowDims, pivotMaxColumnDims }: BrowserDefaults) {
  const t = useT();
  const { projectId, modelId } = useParams<{ projectId: string; modelId: string }>();
  const home = useBuilderWorkingScope(projectId ?? "", modelId ?? "");
  const model = home.model;

  const scratchpadQuery = useQuery({
    queryKey: ["scratchpad-measures", projectId, modelId],
    queryFn: () => scratchpadApi.list(projectId!, modelId!),
    enabled: Boolean(projectId && modelId),
  });

  // Ids of the current user's personal scratchpad measures. A shared view must
  // not embed these — other users cannot resolve them (Bug-6424).
  const scratchpadIds = useMemo(
    () => new Set((scratchpadQuery.data ?? []).map((s) => s.id)),
    [scratchpadQuery.data],
  );
  const selectionsIncludeScratchpad = (sels: MeasureSel[]): boolean =>
    sels.some((s) => scratchpadIds.has(s.measureId));
  // The first selection that maps to a real model measure, used as the saved
  // view's legacy ``measure_id`` pointer. Record Count / scratchpad / empty
  // selections yield "" — the authoritative list lives in config.
  const primaryModelMeasureId = (sels: MeasureSel[]): string =>
    sels.find((s) => realMeasureIds.has(s.measureId))?.measureId ?? "";

  const pivotState = useBuilderStore((s) => s.pivotState);
  const setPivotState = useBuilderStore((s) => s.setPivotState);

  // Selection objects follow reordering, even for two copies of the same
  // measure. Keep display choices out of saved definitions and query keys.
  const [formats, setFormats] = useState(() =>
    pivotState.display?.formats ?? new Map<MeasureSel, MeasureFormatToken | null>());
  const [measureSelections, setMeasureSelections] = useState<MeasureSel[]>(
    pivotState.measureSelections?.length
      ? pivotState.measureSelections
      : pivotState.measureId
        ? [{ measureId: pivotState.measureId, agg: "" }]
        : [],
  );
  const [pendingPivot, setPendingPivot] = useState<{
    selections: MeasureSel[];
    view?: PivotView;
    linkSort?: PivotSort | null;
    libraryScopeKey?: string;
    reviewAggregations: "ordered" | "balances" | false;
    overrides?: Record<number, string>;
  } | null>(null);
  const [rowDimIds, setRowDimIds] = useState<string[]>(pivotState.rowDimIds);
  const [colDimIds, setColDimIds] = useState<string[]>(pivotState.colDimIds);
  const [slicers, setSlicers] = useState(pivotState.slicers);
  const [forceLive, setForceLive] = useState(pivotState.forceLive);

  const [executing, setExecuting] = useState(false);
  const [setupExpanded, setSetupExpanded] = useState(!pivotState.executeResult);
  const executeResult = pivotState.executeResult as ExecuteResponse | null;
  const executedQuery = pivotState.executedQuery;
  // Structured so a load/save/run failure can lead with a friendly, mapped
  // message and keep raw backend/transport text behind an accordion (Bug-8182).
  // Only the friendly message persists to pivotState (a string); the raw detail
  // is transient and re-derived on the next failure.
  const [error, setError] = useState<PivotPanelError | null>(
    pivotState.error ? { message: pivotState.error } : null,
  );
  // Bug-8453 / R5 finding F3: DERIVED, never stored. `executeResult` is
  // persisted in pivotState so results survive panel navigation; a separate
  // useState for the denial verdict did not, so returning to the panel restored
  // the result with rowSecurityDenied back to false -- the warning vanished AND
  // the suppressed pivot came back, rendering the `WHERE 0 = 1` zero as an
  // authoritative grand total. Deriving it makes that desync impossible, and
  // matches how the sibling QueryPanel already does it.
  const rowSecurityDenied = rowSecurityDeniedAll(executeResult);
  const abortRef = useRef<AbortController | null>(null);
  // A grain response belongs to one execution, including consecutive runs
  // with identical selections and filters.
  const [serverTotals, setServerTotals] = useState<{
    query: ExecutedPivotQuery;
    answers: GrainAnswers;
  } | null>(null);
  const subtotalAbortRef = useRef<AbortController | null>(null);
  // Display, export and measure retries all compete for the same panel slots.
  const [limit] = useState(() => createRequestLimiter(TOTALS_REQUEST_LIMIT));

  const clearPivotAnswer = useCallback(() => {
    abortRef.current?.abort();
    subtotalAbortRef.current?.abort();
    ++drillGenerationRef.current;
    setDrillContext(null);
    setDrillResult(null);
    setDrillLoading(false);
    setDrawerOpen(false);
    setCalcDrawerOpen(false);
    setExecuting(false);
    setServerTotals(null);
    setError(null);
    setSetupExpanded(true);
    setPivotState({ executeResult: null, executedQuery: null });
  }, [setPivotState]);

  const [searchParams, setSearchParams] = useSearchParams();
  const hydratedRef = useRef(false);
  useEffect(() => {
    if (hydratedRef.current) return;
    hydratedRef.current = true;
    const qms = searchParams.get("ms");
    const currentSelectionFormat = searchParams.get("msv") === String(PIVOT_VIEW_CONFIG_VERSION);
    const savedSort = searchParams.get("ps");
    const qm = searchParams.get("m");
    const qr = searchParams.get("r");
    const qc = searchParams.get("c");
    const qem = searchParams.get("em");
    const qao = searchParams.get("ao");
    const qsl = searchParams.get("sl");
    const qsub = searchParams.get("sub");
    const qgt = searchParams.get("gt");
    const qecm = searchParams.get("ecm");
    const qcf = searchParams.get("cf");
    const qfl = searchParams.get("fl");
    const qpid = searchParams.get("pid");
    const qgid = searchParams.get("gid");
    const qmp = searchParams.get("mp");
    const qmg = searchParams.get("mg");
    const hasQueryLink = Boolean(qms || qm || qr || qc || qem);
    if (hasQueryLink) {
      clearPivotAnswer();
      setPivotSort(null);
      setSlicers([]);
      // A link names only the settings that differ from the defaults.
      setShowSubtotals(false);
      setShowGrandTotals(true);
      setEmptyCellMode("blank");
      setConditionalFormat({ kind: "none" });
    }
    let linkSelections: MeasureSel[] | undefined;
    if (qms) {
      try {
        linkSelections = decodeMeasureSelections(JSON.parse(qms)).value;
      } catch { /* ignore malformed */ }
    } else if (qm || qem) {
      // Back-compat: build selections from legacy m/em/ao params.
      const ids = qm ? [qm] : [];
      if (qem) ids.push(...qem.split(",").filter(Boolean));
      let ao: Record<string, string> = {};
      if (qao) { try { ao = JSON.parse(qao) ?? {}; } catch { /* ignore */ } }
      linkSelections = decodeMeasureSelections(ids.map(id => ({ measureId: id, agg: ao[id] ?? "" }))).value;
    }
    if (linkSelections) {
      if ((qms && !currentSelectionFormat) || (!qms && linkSelections.some(({ agg }) => agg))) {
        setMeasureSelections([]);
        setPendingPivot({ selections: linkSelections, reviewAggregations: qms ? "ordered" : "balances" });
      } else if (currentSelectionFormat && savedSort) {
        let linkSort: PivotSort | null = null;
        try { linkSort = parsePivotSort(JSON.parse(savedSort)); } catch { /* show unavailable sort */ }
        setMeasureSelections([]);
        setPendingPivot({ selections: linkSelections, reviewAggregations: false, linkSort });
      } else {
        setMeasureSelections(linkSelections);
      }
    }
    if (qr || qms || qm || qem) setRowDimIds(qr?.split(",").filter(Boolean) ?? []);
    if (qc || qms || qm || qem) setColDimIds(qc?.split(",").filter(Boolean) ?? []);
    if (qsl) { try { setSlicers(decodeSlicers(JSON.parse(qsl)).value); } catch { /* ignore malformed */ } }
    if (qsub === "1") setShowSubtotals(true);
    if (qgt === "0") setShowGrandTotals(false);
    if (qecm === "zero" || qecm === "dash") setEmptyCellMode(qecm);
    if (qcf) { try { setConditionalFormat(decodeConditionalFormat(JSON.parse(qcf)).value); } catch { /* ignore malformed */ } }
    // Bug-5712: restore execution mode; keep the current shared working scope
    if (qfl === "1" || hasQueryLink) setForceLive(qfl === "1");
    if (qpid || qgid || qmp || qmg) setScopeRestoreNotice(t("persona.savedScopeUsesCurrent"));
    if (hasQueryLink) {
      const next = new URLSearchParams(searchParams);
      ["ms", "msv", "ps", "m", "r", "c", "em", "ao", "sl", "sub", "gt", "ecm", "cf", "fl", "pid", "tab"].forEach((k) => next.delete(k));
      setSearchParams(next, { replace: true });
    }
  }, [clearPivotAnswer, searchParams, setSearchParams]);

  useEffect(() => {
    setPivotState({
      measureId: measureSelections[0]?.measureId ?? "",
      measureSelections,
      rowDimIds,
      colDimIds,
      slicers,
      forceLive,
      // Persist only the friendly message; the raw detail is transient.
      error: error?.message ?? null,
    });
  }, [measureSelections, rowDimIds, colDimIds, slicers, forceLive, error, setPivotState]);

  useEffect(() => {
    return () => { abortRef.current?.abort(); };
  }, []);
  // The SQL behind the shown answer, which is retained across panel navigation.
  const lastSql = executedQuery?.request.raw_query ?? null;

  // Home binding can identify the selectors even when an Automatic operand
  // persona cannot bind the measure. Only selected measures need a choice.
  const operandDiscovery = useCompositeOperandDiscovery(projectId ?? "", modelId ?? "", home);
  const { discovery, catalogue, catalogueScope } = operandDiscovery;
  const catalogueReady = operandDiscovery.ready;
  const selectedOperandIds = operandDiscovery.operandModelIdsOf(measureSelections.map(({ measureId }) => measureId));
  // Retained operand choices are always sent; the router applies the ones
  // the selected measures' operands use.
  const availability = useTargetAvailability(projectId ?? "", modelId ?? "", {
    query: true, foreignModelIds: [...selectedOperandIds, ...operandDiscovery.retainedModelIds],
  });
  const working = availability.working;
  const { personaId, setPersonaId } = working;
  const measures = useMeasures(projectId ?? "", modelId ?? "", catalogueScope);
  const pickerOperandIds = [...new Set([...selectedOperandIds, ...operandDiscovery.pickerModelIds])].sort();
  const deployedScope = {
    ...working.scope,
    principalKey: working.ready ? working.scope.principalKey : null,
    deployedOnly: true,
  };
  const dimensions = useDimensions(projectId ?? "", modelId ?? "", deployedScope);
  // A retained explicit WHERE field can be valid even when it cannot project.
  // Fetch its definition from the bound filter catalogue only when needed.
  const projectedDimensions = dimensions.data;
  const missingFilterIds = projectedDimensions ? slicers.map(slicer => slicer.dimensionId)
    .filter(id => !projectedDimensions.some(dimension => dimension.id === id)).sort() : [];
  const filterDimensions = useDimensions(projectId ?? "", modelId ?? "", {
    ...deployedScope,
    principalKey: missingFilterIds.length ? deployedScope.principalKey : null,
    filterDimensionIds: missingFilterIds,
  });

  const translations = useModelTranslations(projectId ?? "", modelId ?? "", {
    ...catalogueScope,
    filterDimensionIds: missingFilterIds,
  });

  const localizedMeasures = useMemo(() => {
    const raw = measures.data ?? [];
    const translated = translations.data?.length
      ? raw.map((m) => ({
          ...m,
          display_name: translatedName(translations.data, "measure", m.id, "display_name", m.display_name),
          description: m.description
            && translatedName(translations.data, "measure", m.id, "description", m.description),
        }))
      : raw;
    const scratchpad = (scratchpadQuery.data ?? []).map((s) => ({
      id: s.id,
      name: s.name,
      display_name: t("pivot.scratchpadSuffix", { name: s.display_name || s.name }),
      expression: s.expression,
      default_agg: "SUM",
      data_type: s.data_type,
      format: null,
      measure_type: "calculated",
      source_column_id: null,
      source_column_name: null,
      source_table_id: null,
      user_defined_attribute_id: null,
      user_defined_attribute_name: null,
      is_additive: false,
      _scratchpad: true,
    })) as (Measure & { _scratchpad: boolean })[];
    return [...translated, ...scratchpad];
  }, [measures.data, translations.data, scratchpadQuery.data, t]);

  const availableMeasures = useMemo<Measure[]>(
    () => [recordCountMeasure(t), ...localizedMeasures],
    [localizedMeasures, t],
  );

  // Ids of the model's real, persistable measures (excludes the synthetic
  // Record Count and per-user scratchpad measures). Used to derive the legacy
  // primary ``measure_id`` pointer for a saved view (Bug-6412) and to detect
  // unresolvable measures on load (Bug-6424).
  const realMeasureIds = useMemo(
    () => new Set((measures.data ?? []).map((m) => m.id)),
    [measures.data],
  );
  const isModelMeasureOrRecordCount = useCallback(
    (id: string) => id === RECORD_COUNT_ID || realMeasureIds.has(id),
    [realMeasureIds],
  );
  // Bug-8102 / F-104-02: approved glossary definitions + synonyms so an analyst
  // can see what a measure means at selection time. Only approved entries are
  // surfaced to consumers; attachments link an entry to its measure(s).
  const glossaryQuery = useQuery({
    queryKey: ["glossary", projectId, modelId, "approved", working.contextKey],
    queryFn: () => glossaryApi.list(projectId!, modelId!, "approved", { scope: working.scope }),
    enabled: Boolean(projectId && modelId && working.ready),
  });
  const glossaryByMeasureId = useMemo(() => {
    const map = new Map<string, MeasureGlossaryInfo>();
    for (const entry of glossaryQuery.data ?? []) {
      for (const att of entry.attachments ?? []) {
        if (att.target_type !== "measure" || !att.target_id) continue;
        // First approved entry wins; measures rarely have more than one.
        if (!map.has(att.target_id)) {
          map.set(att.target_id, {
            definition: translatedName(translations.data, "glossary_entry", entry.id, "definition", entry.definition),
            synonyms: entry.synonyms ?? [],
          });
        }
      }
    }
    return map;
  }, [glossaryQuery.data, translations.data]);

  const scopeRef = useRef(working.contextKey);
  scopeRef.current = working.contextKey;
  const previousScopeRef = useRef(executedQuery?.scopeKey ?? null);
  const scopeInitializedRef = useRef(false);
  const drillGenerationRef = useRef(0);
  useEffect(() => () => { ++drillGenerationRef.current; }, []);
  const [scopeRestoreNotice, setScopeRestoreNotice] = useState<string | null>(null);
  const retainedDisplay = pivotState.display;
  const [showSubtotals, setShowSubtotals] = useState(retainedDisplay?.showSubtotals ?? false);
  const [showGrandTotals, setShowGrandTotals] = useState(retainedDisplay?.showGrandTotals ?? true);
  const [displayOptionsOpen, setDisplayOptionsOpen] = useState(false);
  const [emptyCellMode, setEmptyCellMode] = useState<EmptyCellMode>(retainedDisplay?.emptyCellMode ?? "blank");
  const [conditionalFormat, setConditionalFormat] = useState<ConditionalFormat>(
    retainedDisplay?.conditionalFormat ?? { kind: "none" },
  );
  const [thresholdDraft, setThresholdDraft] = useState<string | null>(null);
  const [pivotSort, setPivotSort] = useState<PivotSort | null>(retainedDisplay?.pivotSort ?? null);
  useEffect(() => {
    setPivotState({ display: {
      showSubtotals, showGrandTotals, emptyCellMode, conditionalFormat, pivotSort, formats,
    } });
  }, [showSubtotals, showGrandTotals, emptyCellMode, conditionalFormat, pivotSort, formats, setPivotState]);
  const [sortNotice, setSortNotice] = useState<string | null>(null);

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [calcDrawerOpen, setCalcDrawerOpen] = useState(false);
  const [drillLoading, setDrillLoading] = useState(false);
  const [drillResult, setDrillResult] = useState<DrillThroughResponse | null>(null);
  // Bug-8182 (review B4): structured so the primary drill surface leads with a
  // friendly message and keeps raw backend/transport text collapsed.
  const [drillError, setDrillError] = useState<PivotPanelError | null>(null);
  // Keep the cell's filter decision through paging, even if setup is edited.
  type CellDrill = DrillContext & { filters: DrillThroughFilter[] | null };
  const [drillContext, setDrillContext] = useState<CellDrill | null>(null);
  const [drillPageSize, setDrillPageSize] = useState<DrillPageSize>(DRILL_DEFAULT_SIZE);
  // Accumulated grouping levels for hierarchy drill-down (deeper levels
  // add entries as the user clicks rows).
  const [drillGroupingLevels, setDrillGroupingLevels] = useState<DrillThroughFilter[]>([]);
  const [drillHierarchyId, setDrillHierarchyId] = useState<string | null>(null);
  const [drillHierarchyOptions, setDrillHierarchyOptions] = useState<DrillableHierarchy[]>([]);
  const drillPages = useDrillPages(drillResult, drillPageSize, async (cursor, limit, minimumRows) => {
    if (drillContext) return loadDrillPage(drillContext, drillGroupingLevels, cursor, limit, drillHierarchyId, minimumRows);
  });
  const hierarchiesWithLevels = useHierarchiesWithLevels(projectId ?? "", modelId ?? "", deployedScope);

  type DrillPath = { dimName: string; value: string };
  const [hierarchyDrillPath, setHierarchyDrillPath] = useState<DrillPath[]>([]);
  // Bumped by in-grid hierarchy drill/drill-up to trigger an automatic re-run once
  // rowDimIds/slicers have committed; without it the grid recomputes against the
  // stale result and renders "(null)" row labels.
  const [drillRunToken, setDrillRunToken] = useState(0);

  useEffect(() => {
    // A remounted panel hides the retained answer until the scope owner is
    // ready, then compares its recorded identity instead of discarding it
    // during metadata hydration. A later scope change still clears immediately.
    if (!scopeInitializedRef.current && (!working.ready || !catalogueReady)) return;
    if (working.ready) scopeInitializedRef.current = true;
    if (previousScopeRef.current === working.contextKey && working.ready) return;
    previousScopeRef.current = working.contextKey;
    setFormats(new Map());
    ++drillGenerationRef.current;
    abortRef.current?.abort(); subtotalAbortRef.current?.abort();
    setError(null); setExecuting(false); setServerTotals(null);
    setDrillResult(null); setDrillContext(null); drillPages.reset();
    setDrawerOpen(false); setCalcDrawerOpen(false); setDrillLoading(false);
    setPivotState({ executeResult: null, error: null, executedQuery: null });
  }, [working.contextKey, working.ready, catalogueReady, setPivotState]);

  const qc = useQueryClient();
  const [saveOpen, setSaveOpen] = useState(false);
  const [saveName, setSaveName] = useState("");
  const [saveDesc, setSaveDesc] = useState("");
  const saveMutation = useMutation({
    mutationFn: (data: { name: string; description?: string; query_text: string }) =>
      savedQueriesApi.create(projectId!, modelId!, data),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["savedQueries", projectId, modelId] });
      setSaveOpen(false);
      setSaveName("");
      setSaveDesc("");
    },
  });

  // Saved pivot views
  const [viewMenuOpen, setViewMenuOpen] = useState(false);
  const [viewSaveContextKey, setViewSaveContextKey] = useState("");
  const [viewSaveName, setViewSaveName] = useState("");
  const [viewSaveShared, setViewSaveShared] = useState(false);
  const libraryScope = useSavedLibraryScope(projectId ?? "", modelId ?? "", working);
  const libraryReady = libraryScope.principalReady && !libraryScope.loading && libraryScope.homePersonaReady !== false;
  const { data: views, error: viewLoadError, fetchStatus: viewsFetchStatus } = useQuery({
    queryKey: ["pivotViews", projectId, modelId, libraryScope.contextKey],
    queryFn: ({ signal }) => pivotViewsApi.list(projectId!, modelId!, libraryScope, signal),
    enabled: !!projectId && !!modelId && libraryReady,
    staleTime: 0,
    gcTime: 0,
  });
  const savedViews = libraryReady && viewsFetchStatus === "idle" && !viewLoadError
    ? views ?? []
    : [];

  useEffect(() => {
    if (viewLoadError) setError(toPivotError(viewLoadError, t, t("errors.requestFailed")));
  }, [t, viewLoadError]);

  // Current links and views can also predate a change to the calculation mode.
  function selectionsForPersistence() {
    const fixed = new Set(columnMeasures.filter(aggregationFixedByModel).map(m => m._measureId));
    return measureSelections.map(sel => fixed.has(sel.measureId) ? { ...sel, agg: "" } : sel);
  }

  const handleSaveView = async () => {
    if (!projectId || !modelId || !viewSaveName.trim() ||
      viewSaveContextKey !== working.contextKey || !working.ready || !selectedTargetsRef.current) return;
    // Bug-6424: a shared view must not embed personal scratchpad measures —
    // other users cannot resolve them, so the view would silently degrade.
    // Surface it and block the shared save rather than persisting a broken view.
    if (viewSaveShared && selectionsIncludeScratchpad(measureSelections)) {
      setError({ message: t("pivot.shareScratchpadBlocked") });
      return;
    }
    const sortForSave = sortForPersistence();
    if (pivotSort && !sortForSave) {
      setPivotSort(null);
      setSortNotice(t("pivot.savedSortUnavailable"));
    }
    try {
      await pivotViewsApi.create(projectId, modelId, {
        name: viewSaveName.trim(),
        // Bug-6412: the legacy primary pointer must be a real model measure or
        // empty; Record Count / scratchpad / no first measure would otherwise
        // fail server-side validation. The full selection travels in config.
        measure_id: primaryModelMeasureId(measureSelections),
        row_dim_ids: pivotState.rowDimIds,
        col_dim_ids: pivotState.colDimIds,
        config: buildPivotViewConfig({
          emptyCellMode,
          showSubtotals,
          showGrandTotals,
          measureSelections: selectionsForPersistence(),
          slicers,
          conditionalFormat,
          forceLive,
          personaId,
          factGroupId: working.factGroupId,
          modelPersonas: working.modelPersonas,
          modelFactGroups: working.modelFactGroups,
        }, sortForSave),
        is_shared: viewSaveShared,
      });
      void qc.invalidateQueries({ queryKey: ["pivotViews", projectId, modelId] });
      if (scopeRef.current !== viewSaveContextKey) return;
      setViewSaveName("");
      setViewSaveShared(false);
      setViewMenuOpen(false);
    } catch (err) {
      // Pivot view save failures used to be unhandled rejections logged only to
      // the console; surface them in the existing error Alert (F-029-17).
      setError(toPivotError(err, t, t("errors.requestFailed")));
    }
  };

  function sortForPersistence() {
    if (!pivotSort) return null;
    const identityColumns = pivotSort.target.kind === "column" ? [pivotSort.target.columnKey] : [];
    return resolvePivotSort(pivotSort, columnMeasures, pivot?.colKeys ?? identityColumns) ? pivotSort : null;
  }

  const handleLoadView = (view: PivotView) => {
    const cfg = view.config;
    const selections = selectionsFromView(view);
    const legacy = cfg?.configVersion === undefined || cfg.configVersion === 2;
    setPendingPivot({
      view,
      selections,
      libraryScopeKey: libraryScope.contextKey,
      reviewAggregations: legacy && (Array.isArray(cfg?.measureSelections) ? "ordered" :
        selections.some(({ agg }) => agg) && "balances"),
    });
    setViewMenuOpen(false);
  };

  const applyRestoredPivot = useCallback((selections: MeasureSel[], view?: PivotView, linkSort?: PivotSort | null) => {
    clearPivotAnswer();
    setMeasureSelections(selections);
    const parsedSort = view ? parsePivotViewSortConfig(view.config ?? {}) : {
      sort: linkSort ?? null, issue: linkSort === null ? "invalid-sort" : null,
    };
    const loadedColumns = buildColumnMeasures(selections, availableMeasures, t);
    const identityColumns = parsedSort.sort?.target.kind === "column"
      ? [parsedSort.sort.target.columnKey]
      : [];
    let historicalColumns: PivotColumnMeasure[] | undefined;
    if (parsedSort.sort && view?.config?.configVersion === 2) {
      if (parsedSort.sort.measure.aggregation !== "AS_DEFINED") {
        historicalColumns = buildColumnMeasures(selectionsFromView(view), availableMeasures, t, "v2");
      }
    } else if (parsedSort.sort) {
      // Even an identity which still resolves can now point at an earlier repeat.
      historicalColumns = buildColumnMeasures(selections, availableMeasures, t, "v3");
    }
    const loadedSort = restorePivotSort(parsedSort.sort, loadedColumns, identityColumns, historicalColumns);
    setPivotSort(loadedSort);
    setSortNotice(
      parsedSort.issue === "unsupported-version"
        ? t("pivot.savedSortUnsupportedVersion")
        : parsedSort.issue === "invalid-sort" || (parsedSort.sort && !loadedSort)
          ? t("pivot.savedSortUnavailable")
          : null,
    );
    if (!view) return;

    const cfg = view.config ?? {};
    setRowDimIds(view.row_dim_ids);
    setColDimIds(view.col_dim_ids);
    setPivotState({
      measureId: view.measure_id,
      measureSelections: selections,
      rowDimIds: view.row_dim_ids,
      colDimIds: view.col_dim_ids,
      executeResult: null,
    });
    // Bug-8161 (review B2): decode every loader-consumed field so a historical
    // malformed config (e.g. a shared view saved before the typed contract) is
    // coerced to a safe shape instead of crashing SlicerBar/PivotGrid on read.
    const slicersDecoded = decodeSlicers("slicers" in cfg ? cfg.slicers : undefined);
    const conditionalFormatDecoded = decodeConditionalFormat(
      "conditionalFormat" in cfg ? cfg.conditionalFormat : undefined,
    );
    const configSanitized = !slicersDecoded.ok || !conditionalFormatDecoded.ok;
    setEmptyCellMode(decodeEmptyCellMode("emptyCellMode" in cfg ? cfg.emptyCellMode : undefined));
    setShowSubtotals(decodeBool("showSubtotals" in cfg ? cfg.showSubtotals : undefined, false));
    setShowGrandTotals(decodeBool("showGrandTotals" in cfg ? cfg.showGrandTotals : undefined, true));
    setSlicers(slicersDecoded.value);
    setConditionalFormat(conditionalFormatDecoded.value);
    // Bug-5712: restore execution mode without replacing the current shared working scope
    setForceLive(decodeBool("forceLive" in cfg ? cfg.forceLive : undefined, false));
    if ("personaId" in cfg || "factGroupId" in cfg) setScopeRestoreNotice(t("persona.savedScopeUsesCurrent"));
    setHierarchyDrillPath([]);
    // Review B2: if a historical config carried malformed loader fields we had to
    // drop, tell the user the view was partially recovered (the specific
    // missing-measures notice below takes precedence when it also applies).
    if (configSanitized) {
      setError({ message: t("pivot.loadViewInvalidConfig") });
    }
    // Bug-6424: a shared view authored by another user may reference measures
    // this user cannot see (their scratchpad measures, or measures removed
    // since). Detect the unresolvable selections and surface them rather than
    // letting the corresponding columns vanish silently.
    const unresolved = selections.filter(
      (s) =>
        s.measureId &&
        measures.data !== undefined &&
        !isModelMeasureOrRecordCount(s.measureId) &&
        !scratchpadIds.has(s.measureId),
    );
    if (unresolved.length > 0) {
      setError({ message: t("pivot.loadViewMissingMeasures", { count: unresolved.length }) });
    }
  }, [availableMeasures, clearPivotAnswer, isModelMeasureOrRecordCount, measures.data, scratchpadIds, setPivotState, t]);

  const handleInvalidPivotSort = useCallback(() => {
    setPivotSort(null);
    setSortNotice(t("pivot.savedSortUnavailable"));
  }, [t]);

  const handlePivotSortChange = useCallback((next: PivotSort | null) => {
    setPivotSort(next);
    setSortNotice(null);
  }, []);

  const handleDeleteView = async (viewId: string) => {
    if (!projectId || !modelId) return;
    try {
      await pivotViewsApi.delete(projectId, modelId, viewId, libraryScope);
      void qc.invalidateQueries({ queryKey: ["pivotViews", projectId, modelId] });
    } catch (err) {
      setError(toPivotError(err, t, t("errors.requestFailed")));
    }
  };

  // Owner-only: publish a personal view to the tenant or pull it back (F-029-22).
  const handleToggleShare = async (view: PivotView) => {
    if (!projectId || !modelId) return;
    // Bug-6424: publishing (personal -> shared) must not expose a view that
    // embeds this user's scratchpad measures; other users cannot resolve them.
    // Derive selections the same way load does (incl. legacy-format views) so
    // publish-time and load-time detection stay consistent.
    if (!view.is_shared && selectionsIncludeScratchpad(selectionsFromView(view))) {
      setError({ message: t("pivot.shareScratchpadBlocked") });
      return;
    }
    try {
      await pivotViewsApi.update(projectId, modelId, view.id, {
        is_shared: !view.is_shared,
      }, libraryScope);
      void qc.invalidateQueries({ queryKey: ["pivotViews", projectId, modelId] });
    } catch (err) {
      setError(toPivotError(err, t, t("errors.requestFailed")));
    }
  };

  const handleCopyLink = () => {
    const params = new URLSearchParams();
    if (measureSelections.length) {
      params.set("ms", JSON.stringify(selectionsForPersistence()));
      params.set("msv", String(PIVOT_VIEW_CONFIG_VERSION));
      const sort = sortForPersistence();
      if (sort) params.set("ps", JSON.stringify(sort));
    }
    if (pivotState.rowDimIds.length) params.set("r", pivotState.rowDimIds.join(","));
    if (pivotState.colDimIds.length) params.set("c", pivotState.colDimIds.join(","));
    if (slicers.length) params.set("sl", JSON.stringify(slicers));
    if (showSubtotals) params.set("sub", "1");
    if (!showGrandTotals) params.set("gt", "0");
    if (emptyCellMode !== "blank") params.set("ecm", emptyCellMode);
    if (conditionalFormat.kind !== "none") params.set("cf", JSON.stringify(conditionalFormat));
    // Bug-5712: include execution mode and persona in shareable links
    if (forceLive) params.set("fl", "1");
    if (personaId) params.set("pid", personaId);
    if (working.factGroupId) params.set("gid", working.factGroupId);
    if (Object.keys(working.modelPersonas).length) params.set("mp", JSON.stringify(working.modelPersonas));
    if (Object.keys(working.modelFactGroups).length) params.set("mg", JSON.stringify(working.modelFactGroups));
    params.set("tab", "pivot");
    const url = `${window.location.origin}${window.location.pathname}?${params}`;
    navigator.clipboard.writeText(url).catch(() => {});
  };

  const localizedDimensions = useMemo(() => {
    const byId = new Map((dimensions.data ?? []).map(d => [d.id, d]));
    const filterFields = new Map((filterDimensions.data ?? []).map(d => [d.id, d]));
    for (const slicer of slicers) {
      const field = filterFields.get(slicer.dimensionId);
      if (field && !byId.has(field.id)) byId.set(field.id, field);
    }
    return [...byId.values()].map(d => translations.data?.length ? ({
      ...d,
      display_name: translatedName(translations.data, "dimension", d.id, "display_name", d.display_name ?? d.name),
    }) : d);
  }, [dimensions.data, filterDimensions.data, slicers, translations.data]);
  const visibleDimensions = useMemo(() => {
    const projectedIds = new Set(projectedDimensions?.map(d => d.id));
    return localizedDimensions.filter(d => projectedIds.has(d.id) && !d.is_hidden);
  }, [localizedDimensions, projectedDimensions]);
  const drillCaptions = useMemo(() => new Map(
    [...visibleDimensions, ...localizedMeasures.filter(m => !("_scratchpad" in m))]
      .map(field => [field.name, field.display_name] as const),
  ), [visibleDimensions, localizedMeasures]);

  const dimsById = useMemo(
    () => new Map(localizedDimensions.map(d => [d.id, d])),
    [localizedDimensions],
  );

  const dimsByName = useMemo(() => {
    const m = new Map<string, Dimension>();
    for (const d of dimensions.data ?? []) m.set(d.name, d);
    return m;
  }, [dimensions.data]);

  const hierarchyChildMap = useMemo(() => {
    const map = new Map<string, { childDimName: string; hierarchyName: string; hierarchyId: string }>();
    for (const h of hierarchiesWithLevels.data ?? []) {
      const levelNames = h.levels.map((level) => {
        if (level.key_dimension_ids == null) return level.key_attribute?.name;
        return level.key_dimension_ids.map((id) => dimsById.get(id)?.name).find((name) => name !== undefined);
      });
      for (let i = 0; i < levelNames.length - 1; i++) {
        const parentName = levelNames[i];
        const childName = levelNames[i + 1];
        if (parentName && childName) {
          map.set(parentName, { childDimName: childName, hierarchyName: h.name, hierarchyId: h.id });
        }
      }
    }
    return map;
  }, [hierarchiesWithLevels.data, dimsById]);

  const pendingScopeChanged = pendingPivot?.libraryScopeKey !== undefined &&
    pendingPivot.libraryScopeKey !== libraryScope.contextKey;
  const pendingLegacySelections = pendingPivot?.reviewAggregations && !pendingScopeChanged
    ? pendingPivot.selections : undefined;
  const balancesOnly = pendingPivot?.reviewAggregations === "balances";
  const legacyRecovery = useMemo(() => {
    if (!pendingLegacySelections) return null;
    // React Query can retain catalogue data after a failed background refresh.
    const resolvedMeasures = availableMeasures.filter(({ id }) =>
      id === RECORD_COUNT_ID || (scratchpadIds.has(id) ? scratchpadQuery.isSuccess : catalogueReady && measures.isSuccess),
    );
    return recoverLegacySelections(pendingLegacySelections, resolvedMeasures, balancesOnly);
  }, [availableMeasures, balancesOnly, catalogueReady, measures.isSuccess, pendingLegacySelections, scratchpadIds, scratchpadQuery.isSuccess]);
  const finishPendingPivot = useCallback(
    (selections: MeasureSel[]) => {
      if (pendingScopeChanged) return;
      applyRestoredPivot(selections, pendingPivot?.view, pendingPivot?.linkSort);
      setPendingPivot(null);
    },
    [applyRestoredPivot, pendingPivot, pendingScopeChanged],
  );
  useEffect(() => {
    if (!pendingPivot) return;
    if (pendingScopeChanged) {
      setPendingPivot(null);
    } else if (legacyRecovery && legacyRecovery.choices.length === 0) {
      finishPendingPivot(legacyRecovery.selections);
    } else if (!pendingPivot.reviewAggregations && catalogueReady && measures.isSuccess) {
      // Saved IDs absent from the model catalogue may belong to the scratchpad.
      if (scratchpadQuery.isSuccess ||
          pendingPivot.selections.every(({ measureId }) => isModelMeasureOrRecordCount(measureId))) {
        finishPendingPivot(pendingPivot.selections);
      }
    }
  }, [catalogueReady, finishPendingPivot, isModelMeasureOrRecordCount, legacyRecovery, measures.isSuccess,
      pendingPivot, pendingScopeChanged, scratchpadQuery.isSuccess]);

  // Expand ordered (measure, agg) selections into synthetic column measures
  // whose `.name` is a unique alias so pivot/totals/grid keying works unchanged.
  const columnMeasures = useMemo<PivotColumnMeasure[]>(
    () => buildColumnMeasures(measureSelections, availableMeasures, t, undefined, formats),
    [measureSelections, availableMeasures, t, formats],
  );
  const compatibilityMeasureIds = useMemo(
    () => measureSelections
      .map((selection) => selection.measureId)
      .filter((id) => id && id !== RECORD_COUNT_ID),
    [measureSelections],
  );
  const compatibilityDimensionIds = useMemo(
    () => [
      ...new Set([
        ...visibleDimensions.map((dimension) => dimension.id),
        ...localizedDimensions.map((dimension) => dimension.id),
        ...rowDimIds,
        ...colDimIds,
        ...slicers.map((slicer) => slicer.dimensionId),
      ].filter(Boolean)),
    ],
    [visibleDimensions, localizedDimensions, rowDimIds, colDimIds, slicers],
  );
  const chosenDimensionIds = useMemo(
    () => [...new Set([...rowDimIds, ...colDimIds, ...slicers.map((slicer) => slicer.dimensionId)].filter(Boolean))],
    [rowDimIds, colDimIds, slicers],
  );
  const compatibilityOf = (dimensionIds: string[], enabled: boolean): Parameters<typeof useFieldCompatibility> => [
    projectId ?? "",
    modelId ?? "",
    personaId,
    enabled ? compatibilityMeasureIds : [],
    dimensionIds,
    { ...working.scope, principalKey: working.ready ? working.scope.principalKey : null },
    [...rowDimIds, ...colDimIds],
    activeSlicers(slicers, localizedDimensions).map(({ dimension }) => dimension.id),
  ];
  // Judging every field of a large model takes long. It only greys out the
  // picker, so Run waits for the chosen fields alone and the full list is asked
  // for afterwards: together they would slow each other down.
  const chosenCompatibility = useFieldCompatibility(...compatibilityOf(chosenDimensionIds, chosenDimensionIds.length > 0));
  const fieldCompatibility = useFieldCompatibility(...compatibilityOf(compatibilityDimensionIds, !chosenCompatibility.isLoading));
  const compatibilityMatrix = fieldCompatibility.data ?? chosenCompatibility.data;
  const pivotCompatibility = useMemo(
    () => evaluatePivotCompatibility({
      measureIds: compatibilityMeasureIds,
      rowDimIds,
      colDimIds,
      // This matrix describes projected fields, not explicit WHERE availability.
      // The latter comes from its own bound owner verdict; the complete query
      // is still validated before execution.
      slicers: slicers.filter(slicer => !availability.allowsFilter(slicer.dimensionId)),
      dimensions: localizedDimensions,
      matrix: compatibilityMatrix,
    }),
    [compatibilityMeasureIds, rowDimIds, colDimIds, slicers, localizedDimensions, compatibilityMatrix, availability.ready, availability.scoped, availability.filterDimensions, availability.allowsFilter],
  );
  const measureScopeReason = (id: string) =>
    id === RECORD_COUNT_ID || scratchpadIds.has(id) ? (availability.ready ? "" : t("workingTarget.waiting")) :
      availability.reason("measure", id);
  const measurePickerReason = (id: string) => {
    if (id === RECORD_COUNT_ID || scratchpadIds.has(id) ||
        measureSelections.some(selection => selection.measureId === id)) return measureScopeReason(id);
    // An unselected composite is proved by the catalogue under its operand
    // choices. The current selection's surface may not carry those choices.
    return catalogueReady && !measures.isError && realMeasureIds.has(id) ? "" : t("workingTarget.unavailable");
  };
  const dimensionScopeReasons = Object.fromEntries(localizedDimensions.map(d => [d.id, availability.reason("dimension", d.id)]));
  const filterScopeReasons = Object.fromEntries(localizedDimensions.map(d => [d.id, availability.filterReason(d.id)]));
  const measureScopeReasons = Object.fromEntries(availableMeasures.map(m => [m.id, measurePickerReason(m.id)]));
  const disabledDimensionReasons = {
    ...pivotCompatibility.disabledDimensionReasons,
    ...Object.fromEntries(Object.entries(dimensionScopeReasons).filter(([, reason]) => !!reason)),
  };
  const selectedTargetsAvailable = catalogueReady && availability.ready && pendingPivot === null &&
    dimensions.data !== undefined && !dimensions.isError && !measures.isError &&
    (missingFilterIds.length === 0 || !filterDimensions.isError) &&
    measureSelections.every(s => (s.measureId === RECORD_COUNT_ID || scratchpadIds.has(s.measureId) ||
      realMeasureIds.has(s.measureId)) && !measureScopeReason(s.measureId)) &&
    [...rowDimIds, ...colDimIds].every(id =>
      projectedDimensions?.some(d => d.id === id) && availability.allows("dimension", id)) &&
    slicers.every(s => dimsById.has(s.dimensionId) && availability.allowsFilter(s.dimensionId));
  const pivotActionKey = pivotQueryKey(working.contextKey, measureSelections, rowDimIds, colDimIds, slicers, forceLive);
  const pivotActionRef = useRef(pivotActionKey);
  pivotActionRef.current = pivotActionKey;

  // The inline drawer belongs to the same query as the grid it explains.
  useEffect(() => {
    ++drillGenerationRef.current;
    setDrillContext(null);
    setDrawerOpen(false);
    setCalcDrawerOpen(false);
  }, [pivotActionKey]);
  const selectedTargetsRef = useRef(selectedTargetsAvailable);
  selectedTargetsRef.current = selectedTargetsAvailable;
  function assertQueryTargets() {
    if (!working.ready || !selectedTargetsRef.current) throw new Error(t("workingTarget.unavailable"));
  }
  function handleSelectionsChange(next: MeasureSel[], editedIndex?: number) {
    if (next.some(sel => measurePickerReason(sel.measureId) &&
      !measureSelections.some(prior => prior.measureId === sel.measureId && prior.agg === sel.agg))) return;
    if (editedIndex !== undefined) {
      const prior = measureSelections[editedIndex];
      setFormats(previous => {
        if (!previous.has(prior)) return previous;
        const updated = new Map(previous);
        updated.delete(prior);
        return updated.set(next[editedIndex], previous.get(prior) ?? null);
      });
    }
    setMeasureSelections(next);
  }
  function handleColDimsChange(next: string[]) {
    if (next.some(id => !colDimIds.includes(id) && !availability.allows("dimension", id))) return;
    setColDimIds(next);
  }
  function handleSlicersChange(next: Slicer[]) {
    if (next.some(slicer => !availability.allowsFilter(slicer.dimensionId) &&
      !slicers.some(prior => JSON.stringify(prior) === JSON.stringify(slicer)))) return;
    setSlicers(next);
  }
  const selectedMeasure = columnMeasures[0] ?? null;
  const extraMeasures = useMemo<PivotColumnMeasure[]>(
    () => columnMeasures.slice(1),
    [columnMeasures],
  );
  const rowDims = useMemo<Dimension[]>(
    () => rowDimIds.map((id) => dimsById.get(id)).filter((d): d is Dimension => !!d),
    [rowDimIds, dimsById],
  );
  const colDims = useMemo<Dimension[]>(
    () => colDimIds.map((id) => dimsById.get(id)).filter((d): d is Dimension => !!d),
    [colDimIds, dimsById],
  );

  const drillableRowDims = useMemo(() => {
    const set = new Set<string>();
    for (const d of rowDims) {
      if (hierarchyChildMap.has(d.name)) {
        const child = hierarchyChildMap.get(d.name)!;
        if (dimsByName.has(child.childDimName)) {
          set.add(d.name);
        }
      }
    }
    return set;
  }, [rowDims, hierarchyChildMap, dimsByName]);

  // dimName -> hierarchy name, so the grid can hint which hierarchy a row drills through.
  const drillHierarchyNames = useMemo(() => {
    const map = new Map<string, string>();
    for (const d of rowDims) {
      const child = hierarchyChildMap.get(d.name);
      if (child && dimsByName.has(child.childDimName)) {
        map.set(d.name, child.hierarchyName);
      }
    }
    return map;
  }, [rowDims, hierarchyChildMap, dimsByName]);

  function handleRowDimsChange(ids: string[]) {
    if (ids.some(id => !rowDimIds.includes(id) && !availability.allows("dimension", id))) return;
    setRowDimIds(ids);
    setColDimIds((prev) => prev.filter((id) => !ids.includes(id)));
    setHierarchyDrillPath([]);
  }

  function keepOnlyDimensionIds(ids: string[]) {
    const keep = new Set(ids);
    setRowDimIds((prev) => prev.filter((id) => keep.has(id)));
    setColDimIds((prev) => prev.filter((id) => keep.has(id)));
    setSlicers((prev) => prev.filter((s) => keep.has(s.dimensionId)));
  }

  function removeDimensionIds(ids: string[]) {
    const remove = new Set(ids);
    setRowDimIds((prev) => prev.filter((id) => !remove.has(id)));
    setColDimIds((prev) => prev.filter((id) => !remove.has(id)));
    setSlicers((prev) => prev.filter((s) => !remove.has(s.dimensionId)));
  }

  function handleKeepCommonDimensions() {
    keepOnlyDimensionIds(pivotCompatibility.commonDimensionIds);
  }

  function handleRemoveIncompatibleDimensions() {
    removeDimensionIds(pivotCompatibility.incompatibleDimensionIds);
  }

  function handleSplitIntoSeparatePivots() {
    const firstSelection = measureSelections[0];
    if (!firstSelection) return;
    setMeasureSelections([firstSelection]);
    const firstCompatibleIds =
      compatibilityMatrix?.measures[firstSelection.measureId]?.compatible_dimension_ids;
    if (firstCompatibleIds) keepOnlyDimensionIds(firstCompatibleIds);
  }

  function handleHierarchyDrill(dimName: string, value: string, rawValue?: unknown) {
    const child = hierarchyChildMap.get(dimName);
    if (!child) return;
    const childDim = dimsByName.get(child.childDimName);
    if (!childDim || !availability.allows("dimension", childDim.id) ||
      !availability.allows("dimension", dimsByName.get(dimName)?.id) || !availability.allows("hierarchy", child.hierarchyId)) return;

    setHierarchyDrillPath((prev) => [...prev, { dimName, value }]);

    setRowDimIds((prev) => {
      const parentDim = [...(dimensions.data ?? [])].find((d) => d.name === dimName);
      if (!parentDim) return prev;
      const idx = prev.indexOf(parentDim.id);
      if (idx === -1) return [...prev, childDim.id];
      const next = [...prev];
      next[idx] = childDim.id;
      return next;
    });

    // F-019-11: pin the raw cell value, not the rendered label. A null row
    // becomes an ``is_null`` slicer (was WHERE col = '(null)' → zero rows).
    // A data-row label is one scalar member, so equality is the exact
    // selection; its value travels as text like every other slicer value.
    const dimId = [...(dimensions.data ?? [])].find((d) => d.name === dimName)?.id ?? "";
    const isNullValue = rawValue === null || rawValue === undefined;
    const slicer: Slicer = isNullValue
      ? { dimensionId: dimId, op: "is_null", values: [] }
      : { dimensionId: dimId, op: "eq", values: [String(rawValue)] };

    setSlicers((prev) => [
      ...prev.filter((s) => {
        const d = dimsById.get(s.dimensionId);
        return d?.name !== dimName;
      }),
      slicer,
    ]);

    setDrillRunToken((n) => n + 1);
  }

  function handleHierarchyDrillUp(targetIndex: number) {
    const targetStep = hierarchyDrillPath[targetIndex > 0 ? targetIndex - 1 : 0];
    const targetDim = targetStep ? dimsByName.get(targetStep.dimName) : null;
    if (targetDim && !availability.allows("dimension", targetDim.id)) return;
    const path = hierarchyDrillPath.slice(0, targetIndex);
    setHierarchyDrillPath(path);

    if (path.length === 0) {
      const firstDrillDimName = hierarchyDrillPath[0]?.dimName;
      if (firstDrillDimName) {
        const origDim = dimsByName.get(firstDrillDimName);
        if (origDim) {
          setRowDimIds((prev) => {
            const currentChildName = hierarchyDrillPath[hierarchyDrillPath.length - 1]?.dimName;
            const childInfo = currentChildName ? hierarchyChildMap.get(currentChildName) : null;
            const currentChildDim = childInfo ? dimsByName.get(childInfo.childDimName) : null;
            if (currentChildDim) {
              return prev.map((id) => id === currentChildDim.id ? origDim.id : id);
            }
            return prev;
          });
        }
      }
      setSlicers((prev) =>
        prev.filter((s) => !hierarchyDrillPath.some((p) => {
          const d = dimsById.get(s.dimensionId);
          return d?.name === p.dimName;
        }))
      );
    } else {
      const lastStep = path[path.length - 1];
      const childInfo = hierarchyChildMap.get(lastStep.dimName);
      if (childInfo) {
        const childDim = dimsByName.get(childInfo.childDimName);
        if (childDim) {
          setRowDimIds((prev) => {
            const currentLeafName = hierarchyDrillPath[hierarchyDrillPath.length - 1]?.dimName;
            const currentLeafChild = currentLeafName ? hierarchyChildMap.get(currentLeafName) : null;
            const currentLeafDim = currentLeafChild ? dimsByName.get(currentLeafChild.childDimName) : null;
            if (currentLeafDim) {
              return prev.map((id) => id === currentLeafDim.id ? childDim.id : id);
            }
            return prev;
          });
        }
      }
      setSlicers((prev) => {
        const drillDimNames = new Set(hierarchyDrillPath.map((p) => p.dimName));
        const keepDimNames = new Set(path.map((p) => p.dimName));
        return prev.filter((s) => {
          const d = dimsById.get(s.dimensionId);
          if (!d) return true;
          return !drillDimNames.has(d.name) || keepDimNames.has(d.name);
        });
      });
    }

    setDrillRunToken((n) => n + 1);
  }

  function isCurrentExecution(query: ExecutedPivotQuery, signal: AbortSignal) {
    return !signal.aborted && scopeRef.current === query.scopeKey &&
      pivotActionRef.current === query.actionKey;
  }

  function publishPivotResult(result: ExecuteResponse, query: ExecutedPivotQuery) {
    subtotalAbortRef.current?.abort();
    setPivotState({ executeResult: result, executedQuery: query });
  }

  async function executePivot(publish: boolean) {
    if (!modelId || !selectedMeasure || !model.data || !working.ready || !selectedTargetsAvailable) return;
    if (
      compatibilityLoading ||
      compatibilityUnavailable ||
      pivotCompatibility.hasVerifiedIncompatibilities
    ) return;
    let raw_query: string;
    try {
      raw_query = buildPivotSql(model.data, columnMeasures, rowDims, colDims, slicers, localizedDimensions);
    } catch (err) {
      abortRef.current?.abort();
      if (publish) {
        subtotalAbortRef.current?.abort();
        setServerTotals(null);
        setPivotState({ executeResult: null, executedQuery: null });
      }
      setError({ message: t(err instanceof NumericSlicerRangeError ? "pivot.numericFilterRange" : "pivot.invalidScratchpad") });
      return;
    }
    const request = {
      model_id: modelId,
      raw_query,
      dialect: "postgresql",
      row_limit: pivotMaxCells,
      ...(forceLive ? { force_route: "source" as const } : {}), ...working.request,
    };
    const query: ExecutedPivotQuery = {
      actionKey: pivotActionKey, scopeKey: working.contextKey, request, personaId,
      model: model.data, measures: columnMeasures, rowDims, colDims, slicers,
      slicerDims: localizedDimensions,
    };
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const { signal } = controller;
    setError(null);
    if (publish) {
      subtotalAbortRef.current?.abort();
      setServerTotals(null);
      setPivotState({ executeResult: null, executedQuery: null });
    }
    setExecuting(true);
    try {
      if (availability.scoped) {
        const verdict = await queryRouterApiClient.validate(request, personaId);
        if (!isCurrentExecution(query, signal)) return;
        assertQueryTargets();
        if (verdict?.ok !== true || verdict.field_compatibility?.status === "incompatible") {
          setError({message: verdict?.errors?.join("; ") || t("workingTarget.unavailable")});
          return;
        }
      }
      const result = await queryRouterApiClient.execute(request, personaId, signal);
      if (!isCurrentExecution(query, signal)) return;
      if (publish || rowSecurityDeniedAll(result)) {
        publishPivotResult(result, query);
        setSetupExpanded(false);
      }
      return { result, signal, query };
    } catch (err) {
      if (isCurrentExecution(query, signal)) {
        setPivotState({ executeResult: null, executedQuery: null });
        setError(toPivotError(err, t, t("errors.requestFailed")));
      }
    } finally {
      if (!signal.aborted && scopeRef.current === query.scopeKey) setExecuting(false);
    }
  }

  async function handleRun() {
    await executePivot(true);
  }

  // Re-run the query after an in-grid hierarchy drill/drill-up. The token is bumped
  // in the same state batch as rowDimIds/slicers, so by the time this effect fires
  // those values are committed and handleRun reads the fresh child dimensions.
  useEffect(() => {
    if (drillRunToken === 0) return;
    void handleRun();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drillRunToken]);

  const resultStale = Boolean(executeResult) && (
    executedQuery?.actionKey !== pivotActionKey || !working.ready || !catalogueReady
  );

  const pivot = useMemo(() => {
    if (!executeResult || !executedQuery || resultStale || executeResult.truncated || rowSecurityDenied) return null;
    const { measures: [primary, ...extra], rowDims, colDims } = executedQuery;
    return computePivot(executeResult, primary, rowDims, colDims, extra);
  }, [executeResult, executedQuery, resultStale, rowSecurityDenied]);

  const cellCount = pivot && executedQuery ? pivotCellCount(pivot, executedQuery) : 0;
  const resultOverCellCap = Boolean(executeResult?.truncated) && !resultStale;
  const overCellCap = cellCount > pivotMaxCells;

  const displayPivot = useMemo(() => {
    if (!pivot || !executedQuery) return null;
    const rowLabels = executedQuery.rowDims.map(dim => dimsById.get(dim.id)?.display_name || dim.display_name || dim.name);
    return { ...pivot, rowLabels };
  }, [pivot, executedQuery, dimsById]);

  // Rows ordered by a hidden grand-total column still need that column's totals;
  // the grid and the exports show only the totals their options turn on.
  const sortByGrandColumn = pivotSort?.target.kind === "grand" && !showGrandTotals;
  const totalsNeeded = showSubtotals || showGrandTotals || sortByGrandColumn;

  function totalsForPivot(pivot: PivotModel, measures: PivotColumnMeasure[], answers?: GrainAnswers) {
    const result = new Map<string, TotalsModel | null>();
    if (!totalsNeeded || (!pivot.rowCols.length && !pivot.colCols.length)) return result;
    for (const measure of measures) {
      result.set(measure.name, needsServerSubtotals(measure)
        ? assembleServerTotals(pivot, measure, answers?.get(measure.name))
        : computeTotals(pivot, measure));
    }
    return result;
  }

  const allTotals = useMemo(
    () => pivot && executedQuery && !overCellCap
      ? totalsForPivot(pivot, executedQuery.measures, serverTotals?.query === executedQuery ? serverTotals.answers : undefined)
      : new Map<string, TotalsModel | null>(),
    [pivot, executedQuery, overCellCap, totalsNeeded, serverTotals],
  );

  function requiredGrains(query: ExecutedPivotQuery) {
    return grainSpecsFor(query.rowDims, query.colDims, {
      subtotals: showSubtotals, grandTotals: showGrandTotals, sortByGrandColumn,
    });
  }

  async function fetchServerTotals(
    query: ExecutedPivotQuery, signal: AbortSignal, specs: GrainSpec[], strict: boolean, previous?: GrainAnswers,
  ): Promise<GrainAnswers> {
    // One request per displayed grain answers every measure totalled by the
    // service: at most eight requests, whatever the number of measures, and at
    // most TOTALS_REQUEST_LIMIT of them at once. Only the router's typed answer
    // that a measure has no value at a grain makes that grain be asked again
    // per measure (through the same limit), so one measure's refusal leaves the
    // others; any other failure fails that grain's totals without retrying.
    const measures = query.measures.filter(needsServerSubtotals);
    const answers = new Map(measures.map(measure => [measure.name, new Map<GrainSpec["id"], GrainAnswer>(previous?.get(measure.name))]));
    let stopped = false;
    const cancelled = () => stopped || !isCurrentExecution(query, signal);
    let reportedFailure = false;

    async function fetchGrain(spec: GrainSpec, group: PivotColumnMeasure[]): Promise<void> {
      try {
        const result = await limit(cancelled, async () => {
          assertQueryTargets();
          return queryRouterApiClient.execute({
            ...query.request,
            raw_query: buildGrainSql(query.model, group, spec, query.slicers, query.slicerDims),
          }, query.personaId, signal);
        });
        if (result === undefined || cancelled()) return;
        if (rowSecurityDeniedAll(result)) throw new Error(t("query.rowSecurityDeniedTitle"));
        if (result.truncated) throw new Error(t("pivot.totalsIncomplete"));
        for (const measure of group) answers.get(measure.name)?.set(spec.id, result);
      } catch (err) {
        if (cancelled()) return;
        if (isUndefinedAtGrain(err)) {
          if (group.length > 1) {
            await Promise.all(group.map(measure => fetchGrain(spec, [measure])));
            return;
          }
          answers.get(group[0].name)?.set(spec.id, NOT_ADDITIVE);
          return;
        }
        if (strict) {
          stopped = true;
          throw err;
        }
        for (const measure of group) answers.get(measure.name)?.set(spec.id, TOTAL_FAILED);
        if (!reportedFailure) {
          setError(toPivotError(err, t, t("pivotGrid.totalFailed")));
          reportedFailure = true;
        }
      }
    }

    if (measures.length) await Promise.all(specs.map(spec => fetchGrain(spec, measures)));
    return answers;
  }

  async function prepareExport() {
    const execution = await executePivot(false);
    if (!execution || rowSecurityDeniedAll(execution.result)) return null;
    const { result, query, signal } = execution;
    const [primary, ...extra] = query.measures;
    const freshPivot = result.truncated
      ? null : computePivot(result, primary, query.rowDims, query.colDims, extra);
    if (!freshPivot || pivotCellCount(freshPivot, query) > pivotMaxCells) {
      // The panel explains the limit for the result it shows.
      publishPivotResult(result, query);
      return null;
    }
    try {
      const answers = await fetchServerTotals(query, signal, requiredGrains(query), true);
      if (!isCurrentExecution(query, signal)) return null;
      const totals = totalsForPivot(freshPivot, query.measures, answers);
      setServerTotals({ query, answers });
      publishPivotResult(result, query);
      return {
        pivot: freshPivot, executeResult: result, allTotals: totals,
        rowKeyOrder: sortedPivotRows(freshPivot, query.measures, pivotSort, totals),
        signal,
      };
    } catch (err) {
      if (isCurrentExecution(query, signal)) {
        subtotalAbortRef.current?.abort();
        setPivotState({ executeResult: null, executedQuery: null });
        setError(toPivotError(err, t, t("pivot.exportTotalsFailed")));
      }
      return null;
    }
  }

  useEffect(() => {
    if (!pivot || !executedQuery || overCellCap || !totalsNeeded) return;
    // Export publishes a coherent snapshot. Options may have changed while it ran.
    const previous = serverTotals?.query === executedQuery ? serverTotals.answers : undefined;
    const measures = executedQuery.measures.filter(needsServerSubtotals);
    const missing = requiredGrains(executedQuery).filter(spec =>
      measures.some(measure => !previous?.get(measure.name)?.has(spec.id)));
    if (!missing.length) return;
    const controller = new AbortController();
    subtotalAbortRef.current = controller;
    void fetchServerTotals(executedQuery, controller.signal, missing, false, previous).then(answers => {
      if (isCurrentExecution(executedQuery, controller.signal)) {
        setServerTotals({ query: executedQuery, answers });
      }
    });

    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pivot, executeResult, executedQuery, overCellCap, serverTotals, showSubtotals, showGrandTotals, sortByGrandColumn]);

  // The clicked measure may be a synthetic column measure; drill-through must
  // target the underlying real measure id, never the per-column alias.
  function realMeasureId(m: Measure): string {
    return (m as PivotColumnMeasure)._measureId ?? m.id;
  }

  async function fireDrill(
    filters: DrillThroughFilter[],
    drillMeasure: Measure,
    groupingLevels: DrillThroughFilter[],
    cursor: string | null,
    limit: number,
    hierarchyId: string | null,
    origin?: DrillThroughResponse | null,
  ) {
    if (!working.ready || isCalculatedMeasure(drillMeasure)) return;
    assertQueryTargets();
    availability.assertAvailable("measure", realMeasureId(drillMeasure));
    if (hierarchyId) availability.assertAvailable("hierarchy", hierarchyId);
    const invocation = buildDrillInvocation({
      measure: drillMeasure as PivotColumnMeasure,
      groupingLevels,
      filters,
      limit,
      cursor,
      hierarchyId,
      forceLive,
    });
    return queryRouterApiClient.drillThrough(
      invocation.measureId,
      { ...invocation.request, ...working.request, expected_deployed_version_id: working.scope.deployedVersionId ?? undefined },
      personaId ?? origin?.persona_id ?? personaId,
    );
  }

  async function loadDrillPage(
    cell: CellDrill,
    groupingLevels: DrillThroughFilter[],
    cursor: string | null,
    limit: number,
    hierarchyId: string | null,
    minimumRows = 0,
    origin = drillResult,
  ) {
    if (!working.ready || cell.filters === null) return;
    const requestScopeKey = working.contextKey;
    const generation = ++drillGenerationRef.current;
    setDrillError(null);
    setDrillLoading(true);
    try {
      const result = await fireDrill(cell.filters, cell.measure, groupingLevels, cursor, limit, hierarchyId, origin);
      if (scopeRef.current !== requestScopeKey || generation !== drillGenerationRef.current) return;
      // Bug-8453 / R6 finding 1: this is the PRIMARY drill surface -- every
      // pivot-cell click lands here and feeds DrillThroughPanel. An RLS
      // deny-all returns zero detail rows, which rendered as "0 rows" and is
      // indistinguishable from "this cell has no underlying data": a claim
      // about the business, not about the analyst's access. R5 wired the
      // calculated-measure sub-drill (DrillMiniPanel) and the Excel drill
      // panel but missed this one; mirrors DrillMiniPanel's pattern exactly.
      // Safe to clear: loadDrillPage REPLACES the result on every page
      // (cursor pagination, no accumulation), so no already-shown rows are
      // discarded here.
      if (result && rowSecurityDeniedAll(result)) {
        setDrillResult(null);
        setDrillError({ message: t("query.rowSecurityDeniedBody") });
        return;
      }
      if (origin && result) checkDrillIdentity(origin, result);
      if (result && result.rows.length >= minimumRows) setDrillResult(result);
      return result;
    } catch (err) {
      if (scopeRef.current === requestScopeKey && generation === drillGenerationRef.current) {
        if (drillModelChanged(err) || (drillResult && drillAccessChanged(err))) {
          setDrillResult(null);
          setDrillHierarchyOptions([]);
          setDrillError({ message: t(drillModelChanged(err) ? "drill.modelChanged" : "drill.accessChanged") });
        } else setDrillError(toPivotError(err, t, t("drill.loadFailed")));
      }
    } finally {
      if (scopeRef.current === requestScopeKey && generation === drillGenerationRef.current) setDrillLoading(false);
    }
  }

  function buildInitialGroupingLevels(coord: CellCoord): DrillThroughFilter[] {
    return createInitialGroupingLevels(coord, rowDims, colDims);
  }

  async function handleCellClick(coord: CellCoord, clickedMeasure: Measure) {
    // Record-count columns have no underlying measure to drill into.
    if (!working.ready || !selectedTargetsAvailable || (clickedMeasure as PivotColumnMeasure)._recordCount ||
      !availability.allows("measure", realMeasureId(clickedMeasure))) return;
    const requestScopeKey = working.contextKey;
    const generation = ++drillGenerationRef.current;
    let drillFilters;
    try {
      drillFilters = buildSlicerFilters(slicers, dimsById);
    } catch (err) {
      if (!(err instanceof NumericSlicerRangeError)) throw err;
      setError({ message: t("pivot.numericFilterRange") });
      return;
    }
    const cell = { measure: clickedMeasure, coord, filters: drillFilters };
    setDrillContext(cell);
    const calculated = drillFilters !== null && isCalculatedMeasure(clickedMeasure);
    const levels = drillFilters === null || calculated ? [] : buildInitialGroupingLevels(coord);
    setDrillGroupingLevels(levels);
    setDrillHierarchyId(null);
    setDrillHierarchyOptions([]);
    setDrillResult(null);
    drillPages.reset();
    setCalcDrawerOpen(calculated);
    setDrawerOpen(!calculated);
    // The previous cell's error is not this cell's (Bug-9156): with several
    // hierarchies no page loads until one is picked, so it would stay shown.
    setDrillError(drillFilters === null ? { message: t("drill.notEqualDayUnsupported") } : null);
    if (drillFilters === null || calculated) {
      setDrillLoading(false);
      return;
    }
    setDrillLoading(true);
    try {
      const opts = await queryRouterApiClient.drillOptions(
        realMeasureId(clickedMeasure),
        { grouping_levels: levels, ...working.request, expected_deployed_version_id: working.scope.deployedVersionId ?? undefined },
        personaId,
      );
      if (scopeRef.current !== requestScopeKey || generation !== drillGenerationRef.current) return;
      setDrillHierarchyOptions(opts.hierarchies);
      if (opts.hierarchies.length === 1) {
        const hid = opts.hierarchies[0].hierarchy_id;
        setDrillHierarchyId(hid);
        setDrillLoading(false);
        await loadDrillPage(cell, levels, null, drillPageSize, hid, 0, null);
      } else if (opts.hierarchies.length === 0) {
        setDrillLoading(false);
        await loadDrillPage(cell, levels, null, drillPageSize, null, 0, null);
      } else {
        // multiple hierarchies -> picker shown in drawer
        setDrillLoading(false);
      }
    } catch (err) {
      if (scopeRef.current !== requestScopeKey || generation !== drillGenerationRef.current) return;
      setDrillLoading(false);
      if (drillModelChanged(err)) {
        setDrillHierarchyOptions([]);
        setDrillError({ message: t("drill.modelChanged") });
        return;
      }
      await loadDrillPage(cell, levels, null, drillPageSize, null, 0, null);
    }
  }

  async function handleSelectHierarchy(hid: string | null) {
    if (!drillContext) return;
    drillPages.reset();
    setDrillResult(null);
    setDrillHierarchyId(hid);
    await loadDrillPage(drillContext, drillGroupingLevels, null, drillPageSize, hid);
  }

  async function handleDrillRow(
    row: Record<string, unknown>,
    hierarchyId: string,
    pathEntry: HierarchyPathEntry,
  ) {
    if (!drillContext) return;
    const newLevel: DrillThroughFilter = {
      column: pathEntry.dimension_name,
      op: "eq",
      value: drillMember(dimsByName.get(pathEntry.dimension_name), pathEntry.value),
    };
    const nextLevels = [...drillGroupingLevels, newLevel];
    setDrillResult(null);
    setDrillGroupingLevels(nextLevels);
    setDrillHierarchyId(hierarchyId);
    drillPages.reset();
    await loadDrillPage(drillContext, nextLevels, null, drillPageSize, hierarchyId);
  }

  async function exportDrillDetails() {
    if (!drillContext || !drillResult || !working.ready || drillLoading) return;
    const { filters, measure } = drillContext;
    if (filters === null) return;
    const generation = ++drillGenerationRef.current;
    const current = () => generation === drillGenerationRef.current && scopeRef.current === working.contextKey;
    setDrillLoading(true);
    setDrillError(null);
    try {
      const status = await exportDrillCsv(measure.display_name, drillResult,
        (cursor, limit) => fireDrill(filters, measure, drillGroupingLevels, cursor, limit, null, drillResult),
        current,
      );
      if (!current() || !status || status === "complete") return;
      if (status === "denied") setDrillResult(null);
      setDrillError({ message: t(status === "denied" ? "query.rowSecurityDeniedBody" : "drill.exportIncomplete") });
    } catch (err) {
      if (current()) {
        if (drillModelChanged(err) || (drillResult && drillAccessChanged(err))) {
          setDrillResult(null);
          setDrillHierarchyOptions([]);
          setDrillError({ message: t(drillModelChanged(err) ? "drill.modelChanged" : "drill.accessChanged") });
        } else setDrillError(toPivotError(err, t, t("drill.loadFailed")));
      }
    } finally {
      if (current()) setDrillLoading(false);
    }
  }

  async function handleDrillPageSizeChange(size: DrillPageSize) {
    setDrillResult(null);
    setDrillPageSize(size);
    if (!drillContext) return;
    drillPages.reset();
    await loadDrillPage(drillContext, drillGroupingLevels, null, size, drillHierarchyId);
  }

  const isVariantMeasure = selectedMeasure ? isTimeVariantMeasure(selectedMeasure) : false;
  const grainDims = useMemo<Dimension[]>(
    () => [...rowDims, ...colDims],
    [rowDims, colDims],
  );
  const hasTimeDimInGrain = grainDims.some((d) => d.is_time_dim);
  const variantNeedsTimeDim = isVariantMeasure && !hasTimeDimInGrain;
  // A measure on its own has no field to combine with.
  const selectionNeedsVerdict = compatibilityMeasureIds.length > 0 && chosenDimensionIds.length > 0;
  const compatibilityLoading =
    selectionNeedsVerdict && !compatibilityMatrix &&
    (chosenCompatibility.isLoading || fieldCompatibility.isLoading);
  const compatibilityUnavailable =
    selectionNeedsVerdict && !compatibilityLoading && !compatibilityMatrix;

  const runDisabled =
    !working.ready ||
    !selectedTargetsAvailable ||
    !selectedMeasure ||
    executing ||
    !model.data ||
    measures.isLoading ||
    dimensions.isLoading ||
    compatibilityLoading ||
    compatibilityUnavailable ||
    variantNeedsTimeDim ||
    pivotCompatibility.hasVerifiedIncompatibilities;

  const setupOpen = setupExpanded || !executeResult;
  const measureSummary = columnMeasures.length
    ? columnMeasures.map((m) => m.display_name || m.name).join(", ")
    : t("pickerBar.none");
  const compatibilityMessages = useMemo(
    () => [...new Set(pivotCompatibility.selectedIssues.map((issue) => issue.message))],
    [pivotCompatibility.selectedIssues],
  );
  const showMultiMeasureCompatibility =
    compatibilityMeasureIds.length > 1 &&
    (pivotCompatibility.hasVerifiedIncompatibilities || pivotCompatibility.noCommonDimensions);
  const restoreCatalogueFetching = home.loading || discovery.isFetching || measures.isFetching || scratchpadQuery.isFetching;
  const restoreCatalogueError = discovery.isError || measures.isError || scratchpadQuery.isError;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%", p: 1, gap: 1 }}>
      <UnsavedDeployWarning />
      {!working.ready && <Alert severity={working.loading ? "info" : "warning"}>
        {t(working.loading ? "persona.choicesLoading" : "persona.scopeNotReady")}
      </Alert>}
      {home.ready && !catalogueReady && <Alert severity={discovery.isPending ? "info" : "warning"}>
        {t(discovery.isPending ? "workingTarget.waiting" : "workingTarget.unavailable")}
      </Alert>}
      {scopeRestoreNotice && <Alert severity="info">{scopeRestoreNotice}</Alert>}

      <Paper
        variant="outlined"
        sx={{
          px: 1,
          py: 0.75,
          borderRadius: 1,
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: setupOpen ? 0.75 : 0,
          flexShrink: 0,
        }}
      >
        <Stack direction="row" alignItems="center" justifyContent="space-between" gap={1} flexWrap="wrap">
          <Stack direction="row" gap={0.75} alignItems="center" flexWrap="wrap" minWidth={0}>
            <Typography variant="subtitle2" fontWeight={700}>
              {t("pivot.panelTitle")}
            </Typography>
            <Typography variant="caption" color="text.secondary" noWrap sx={{ maxWidth: 360 }}>
              {t("pivot.summaryMeasures", { measures: measureSummary })}
              {" · "}
              {t("pivot.summaryRows", { count: String(rowDimIds.length) })}
              {" · "}
              {t("pivot.summaryCols", { count: String(colDimIds.length) })}
              {slicers.length > 0 && (
                <>
                  {" · "}
                  {t("pivot.summaryFilters", { count: String(slicers.length) })}
                </>
              )}
            </Typography>
          </Stack>
          <Stack direction="row" gap={0.75} alignItems="center">
            {executeResult && (
              <Button size="small" variant="text" onClick={() => setSetupExpanded((v) => !v)}>
                {setupOpen ? t("pivot.hide") : t("pivot.edit")}
              </Button>
            )}
            <Button
              variant="contained"
              size="small"
              startIcon={<PlayArrowIcon fontSize="small" />}
              disabled={runDisabled}
              onClick={handleRun}
            >
              {executing ? t("pickerBar.running") : t("pickerBar.run")}
            </Button>
          </Stack>
        </Stack>

        <Collapse in={setupOpen} timeout="auto" unmountOnExit>
          <Stack spacing={0.75}>
            <Divider />
            {(pivotCompatibility.hasVerifiedIncompatibilities || showMultiMeasureCompatibility) && (
              <Alert severity={pivotCompatibility.hasVerifiedIncompatibilities ? "warning" : "info"} sx={{ py: 0.25 }}>
                <Stack spacing={0.75}>
                  {showMultiMeasureCompatibility ? (
                    <Typography variant="body2">
                      {t("pivotCompatibility.multiSummary")}
                    </Typography>
                  ) : (
                    compatibilityMessages.map((message) => (
                      <Typography key={message} variant="body2">
                        {message}
                      </Typography>
                    ))
                  )}

                  {showMultiMeasureCompatibility && (
                    <Stack spacing={0.75}>
                      {pivotCompatibility.commonDimensionNames.length > 0 ? (
                        <Typography variant="caption">
                          {t("pivotCompatibility.commonDimensions", {
                            names: pivotCompatibility.commonDimensionNames.join(", "),
                          })}
                        </Typography>
                      ) : (
                        <Typography variant="caption">
                          {t("pivotCompatibility.noCommonDimensions")}
                        </Typography>
                      )}

                      {pivotCompatibility.conflictsByMeasure.length > 0 && (
                        <Box
                          component="table"
                          sx={{
                            borderCollapse: "collapse",
                            width: "100%",
                            "& th, & td": {
                              borderBottom: "1px solid",
                              borderColor: "divider",
                              py: 0.25,
                              pr: 1,
                              textAlign: "left",
                              verticalAlign: "top",
                              fontSize: 12,
                            },
                          }}
                        >
                          <Box component="thead">
                            <Box component="tr">
                              <Box component="th">{t("pivotCompatibility.measure")}</Box>
                              <Box component="th">{t("pivotCompatibility.cannotUseWith")}</Box>
                              <Box component="th">{t("pivotCompatibility.canUseWith")}</Box>
                            </Box>
                          </Box>
                          <Box component="tbody">
                            {pivotCompatibility.conflictsByMeasure.map((conflict) => (
                              <Box component="tr" key={conflict.measureId}>
                                <Box component="td">{conflict.measureName}</Box>
                                <Box component="td">{conflict.incompatibleDimensionNames.join(", ")}</Box>
                                <Box component="td">
                                  {conflict.compatibleDimensionNames.join(", ") || t("pickerBar.none")}
                                </Box>
                              </Box>
                            ))}
                          </Box>
                        </Box>
                      )}

                      <Stack direction="row" gap={0.75} flexWrap="wrap">
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={!pivotCompatibility.actions.keep_common_dimensions}
                          onClick={handleKeepCommonDimensions}
                        >
                          {t("pivotCompatibility.keepCommon")}
                        </Button>
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={!pivotCompatibility.actions.split_pivot}
                          onClick={handleSplitIntoSeparatePivots}
                        >
                          {t("pivotCompatibility.splitPivot")}
                        </Button>
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={!pivotCompatibility.actions.remove_incompatible_dimensions}
                          onClick={handleRemoveIncompatibleDimensions}
                        >
                          {t("pivotCompatibility.removeIncompatible")}
                        </Button>
                      </Stack>
                    </Stack>
                  )}
                </Stack>
              </Alert>
            )}
            {!selectedTargetsAvailable && working.ready && <Alert severity="warning">{t(
              availability.ready && !dimensions.isLoading && !filterDimensions.isLoading && !measures.isLoading
                ? "workingTarget.unavailable" : "workingTarget.waiting",
            )}</Alert>}
            <PickerBar
              maxRowDims={pivotMaxRowDims}
              maxColumnDims={pivotMaxColumnDims}
              formats={formats}
              onFormatChange={(selection, token) => setFormats(previous => {
                const next = new Map(previous);
                for (const key of next.keys()) if (!measureSelections.includes(key)) next.delete(key);
                return next.set(selection, token);
              })}
              measures={availableMeasures}
              glossaryByMeasureId={glossaryByMeasureId}
              dimensions={visibleDimensions}
              selections={measureSelections}
              rowDimIds={rowDimIds}
              colDimIds={colDimIds}
              executing={executing}
              forceLive={forceLive}
              runDisabled={runDisabled}
              disabledDimensionReasons={disabledDimensionReasons}
              disabledMeasureReasons={measureScopeReasons}
              contextKey={working.contextKey}
              onSelectionsChange={handleSelectionsChange}
              onRowDimsChange={handleRowDimsChange}
              onColDimsChange={handleColDimsChange}
              onForceLiveChange={setForceLive}
              onRun={handleRun}
              hideRunButton
            />

            <Divider />

            <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
              <Typography variant="caption" sx={{ fontWeight: 700, color: "text.secondary" }}>
                {t("pivot.filtersLabel")}
              </Typography>
              <PersonaPicker
                projectId={projectId ?? ""}
                modelId={modelId ?? ""}
                value={personaId}
                onChange={setPersonaId}
                factGroupValue={working.factGroupId}
                onFactGroupChange={working.setFactGroupId}
                principalKey={working.scope.principalKey}
                disabled={!working.scope.principalKey}
              />
              <ModelPersonaPickers
                projectId={projectId ?? ""}
                modelIds={pickerOperandIds}
                value={catalogue.modelPersonas}
                onChange={catalogue.setModelPersonas}
                factGroupValue={catalogue.modelFactGroups}
                onFactGroupChange={catalogue.setModelFactGroups}
                helpKey="persona.pivotOperandHelp"
                principalKey={home.scope.principalKey}
                disabled={!home.scope.principalKey}
              />
              <SlicerBar
                projectId={projectId ?? ""}
                modelId={modelId ?? ""}
                modelSlug={model.data?.slug ?? ""}
                dimensions={localizedDimensions}
                slicers={slicers}
                personaId={personaId}
                scope={working.scope}
                scopeReady={working.ready && selectedTargetsAvailable}
                disabledReasons={filterScopeReasons}
                pickerDisabledReasons={disabledDimensionReasons}
                filterOnlyDimensionIds={missingFilterIds}
                onChange={handleSlicersChange}
              />
            </Stack>
          </Stack>
        </Collapse>
      </Paper>

      {variantNeedsTimeDim && (
        <Alert severity="info">
          {t("pivot.variantNeedsTimeDim", { name: selectedMeasure?.display_name || selectedMeasure?.name || "", kind: selectedMeasure?.variant_kind || "" })}
        </Alert>
      )}

      {compatibilityUnavailable && (
        <Alert severity="warning">
          {t("pivotCompatibility.unavailable")}
        </Alert>
      )}

      {error && <PivotErrorAlert error={error} />}

      {/* Bug-8453 / R3 finding B-2: shown regardless of row count, because a
          denied query still returns a row for COUNT-shaped SQL. */}
      {rowSecurityDenied && (
        <Alert severity="warning">
          <AlertTitle>{t("query.rowSecurityDeniedTitle")}</AlertTitle>
          {t("query.rowSecurityDeniedBody")}
        </Alert>
      )}

      {sortNotice && (
        <Alert severity="warning" onClose={() => setSortNotice(null)}>
          {sortNotice}
        </Alert>
      )}

      {/* R4 finding 4: a denied result still carries a COUNT-shaped 0 from
          `WHERE 0 = 1`. The warning above tells the truth, but a screenshot
          of the pivot cell does not travel with it, so suppress the value
          entirely -- the same doctrine the subtotals loop already applies
          by refusing to publish a denied grain. */}
      {executeResult && !rowSecurityDenied && (
        <Paper
          variant="outlined"
          sx={{
            p: 1,
            borderRadius: 1,
            bgcolor: "background.paper",
            display: "flex",
            flexDirection: "column",
            gap: 1,
            flexShrink: 0,
          }}
        >
          <Stack direction="row" alignItems="center" justifyContent="space-between" gap={1} flexWrap="wrap">
            <Stack direction="row" gap={1.5} alignItems="center" flexWrap="wrap">
              <TableViewIcon fontSize="small" color="action" />
              <Typography variant="subtitle2" fontWeight={700}>
                {t("pivot.resultsLabel")}
              </Typography>
              <Tooltip
                title={routeReason(executeResult.route_type, executeResult.reason, t, executeResult.cache_status, executeResult.cached_parts)}
                placement="top"
                arrow
              >
                <Typography
                  variant="caption"
                  sx={{
                    fontWeight: 700,
                    color: routeStyle(executeResult.route_type).color,
                  }}
                >
                  {t("pivot.routeBadge", { route: routeLabel(executeResult.route_type, t, executeResult.cache_status, executeResult.cached_parts) })}
                </Typography>
              </Tooltip>
              <FreshnessIndicator
                routeType={executeResult.route_type}
                freshness={executeResult.freshness}
                cacheStatus={executeResult.cache_status}
              />
              {executeResult.narrowed_by_row_security && (
                <Typography variant="caption" color="text.secondary" data-testid="pivot-row-security-narrowed">
                  {t("pivot.rowSecurityNarrowed")}
                </Typography>
              )}
              <Typography variant="caption" color="text.secondary">
                {t("pivot.rowsReturned", { count: executeResult.rows_returned })}
              </Typography>
              <Typography variant="caption" color="text.secondary">
                {t("pivot.executionMs", { ms: String(executeResult.execution_ms) })}
              </Typography>
              {executeResult.bytes_processed > 0 && (
                <Typography variant="caption" color="text.secondary">
                  {t("pivot.bytesProcessed", {
                    count: executeResult.bytes_processed,
                    bytes: executeResult.bytes_processed.toLocaleString(),
                  })}
                </Typography>
              )}
            </Stack>

            <Stack direction="row" gap={0.75} alignItems="center" flexWrap="wrap">
              <Button
                size="small"
                variant="outlined"
                onClick={() => setDisplayOptionsOpen((v) => !v)}
              >
                {t("pivot.optionsButton")}
              </Button>
              <Tooltip title={t("pivot.savedViews")}>
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={savedViews.length > 0 ? <BookmarkIcon fontSize="small" /> : <BookmarkBorderIcon fontSize="small" />}
                  onClick={() => { setViewSaveContextKey(working.contextKey); setViewMenuOpen(true); }}
                >
                  {savedViews.length > 0 ? t("pivot.viewsCount", { count: String(savedViews.length) }) : t("pivot.viewsButton")}
                </Button>
              </Tooltip>
              {measureSelections.length > 0 && (
                <Tooltip title={t("pivot.copyShareableLinkTooltip")}>
                  <Button
                    size="small"
                    variant="outlined"
                    startIcon={<LinkIcon fontSize="small" />}
                    onClick={handleCopyLink}
                  >
                    {t("pivot.linkButton")}
                  </Button>
                </Tooltip>
              )}
              {pivot && selectedMeasure && !overCellCap && (
                <>
                  <ExportMenu
                    measure={selectedMeasure}
                    extraMeasures={extraMeasures}
                    prepareExport={prepareExport}
                    disabled={executing}
                    showSubtotals={showSubtotals}
                    showGrandTotals={showGrandTotals}
                    currency={model.data?.display_currency}
                  />
                  {lastSql && (
                    <Tooltip title={t("pivot.saveAsNamedQueryTooltip")}>
                      <Button
                        size="small"
                        variant="outlined"
                        startIcon={<SaveIcon fontSize="small" />}
                        onClick={() => setSaveOpen(true)}
                      >
                        {t("pivot.saveButton")}
                      </Button>
                    </Tooltip>
                  )}
                </>
              )}
            </Stack>
          </Stack>

          <Collapse in={displayOptionsOpen} timeout="auto" unmountOnExit>
            <Divider sx={{ my: 1 }} />
            <Stack direction="row" gap={1.5} alignItems="center" flexWrap="wrap">
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={showSubtotals}
                    onChange={(_, v) => setShowSubtotals(v)}
                  />
                }
                label={<Typography variant="caption">{t("pivot.subtotals")}</Typography>}
                sx={{ mr: 0 }}
              />
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={showGrandTotals}
                    onChange={(_, v) => setShowGrandTotals(v)}
                  />
                }
                label={<Typography variant="caption">{t("pivot.grandTotals")}</Typography>}
                sx={{ mr: 0 }}
              />
              <FormControl size="small" sx={{ minWidth: 130 }}>
                <InputLabel>{t("pivot.emptyCells")}</InputLabel>
                <Select inputProps={{ "aria-label": t("pivot.emptyCells") }}
                  label={t("pivot.emptyCells")}
                  value={emptyCellMode}
                  onChange={(e) => setEmptyCellMode(e.target.value as EmptyCellMode)}
                >
                  <MenuItem value="blank">{t("pivot.blank")}</MenuItem>
                  <MenuItem value="zero">{t("pivot.zero")}</MenuItem>
                  <MenuItem value="dash">{t("pivot.dash")}</MenuItem>
                </Select>
              </FormControl>
              <FormControl size="small" sx={{ minWidth: 150 }}>
                <InputLabel>{t("pivot.cellShading")}</InputLabel>
                <Select inputProps={{ "aria-label": t("pivot.cellShading") }}
                  label={t("pivot.cellShading")}
                  value={conditionalFormat.kind}
                  onChange={(e) => {
                    const k = e.target.value;
                    if (k === "none") setConditionalFormat({ kind: "none" });
                    else if (k === "color-scale") setConditionalFormat({ kind: "color-scale", low: "#ffffff", high: "#4472C4" });
                    else if (k === "data-bars") setConditionalFormat({ kind: "data-bars", color: "#4472C4" });
                    else if (k === "threshold") setConditionalFormat({ kind: "threshold", below: "#FFCCCC", above: "#CCFFCC", threshold: "0" });
                  }}
                >
                  <MenuItem value="none">{t("pivot.none")}</MenuItem>
                  <MenuItem value="color-scale">{t("pivot.colorScale")}</MenuItem>
                  <MenuItem value="data-bars">{t("pivot.dataBars")}</MenuItem>
                  <MenuItem value="threshold">{t("pivot.threshold")}</MenuItem>
                </Select>
              </FormControl>
              {conditionalFormat.kind === "threshold" && (
                <TextField
                  size="small"
                  label={t("pivot.threshold")}
                  value={thresholdDraft ?? conditionalFormat.threshold}
                  onChange={(e) => {
                    const v = e.target.value;
                    setThresholdDraft(v);
                    if (parseExactDecimal(v)) {
                      setConditionalFormat({ ...conditionalFormat, threshold: v.trim() });
                    }
                  }}
                  error={thresholdDraft !== null && !parseExactDecimal(thresholdDraft)}
                  onBlur={() => setThresholdDraft(null)}
                  sx={{ width: 210 }}
                  inputProps={{ "aria-label": t("pivot.thresholdValueAria") }}
                />
              )}
            </Stack>
          </Collapse>
        </Paper>
      )}

      {pivot && overCellCap && (
        <Alert severity="error">
          {t("pivot.cellsOverCap", { count: cellCount.toLocaleString(), limit: pivotMaxCells.toLocaleString() })}
        </Alert>
      )}
      {resultOverCellCap && (
        <Alert severity="error">
          {t("pivot.resultOverCellCap", { limit: pivotMaxCells.toLocaleString() })}
        </Alert>
      )}

      {hierarchyDrillPath.length > 0 && (
        <Stack direction="row" gap={0.5} alignItems="center" flexWrap="wrap">
          <Typography
            variant="caption"
            sx={{ cursor: "pointer", color: "primary.main", fontWeight: 600, "&:hover": { textDecoration: "underline" } }}
            onClick={() => handleHierarchyDrillUp(0)}
          >
            {t("pivot.allBreadcrumb")}
          </Typography>
          {hierarchyDrillPath.map((step, i) => (
            <Stack key={i} direction="row" alignItems="center" gap={0.5}>
              <Typography variant="caption" color="text.disabled">/</Typography>
              <Typography
                variant="caption"
                sx={{
                  cursor: i < hierarchyDrillPath.length - 1 ? "pointer" : "default",
                  color: i < hierarchyDrillPath.length - 1 ? "primary.main" : "text.primary",
                  fontWeight: i < hierarchyDrillPath.length - 1 ? 600 : 400,
                  "&:hover": i < hierarchyDrillPath.length - 1 ? { textDecoration: "underline" } : {},
                }}
                onClick={() => i < hierarchyDrillPath.length - 1 && handleHierarchyDrillUp(i + 1)}
              >
                {/* F-019-16: show the dimension's display name, not its technical name. */}
                {(dimsByName.get(step.dimName)?.display_name || step.dimName)}: {step.value}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}

      {(!executeResult || resultStale) && !executing && (
        <Paper
          variant="outlined"
          sx={{
            flex: 1,
            minHeight: 220,
            borderRadius: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            bgcolor: ui.mutedBg,
            color: ui.muted,
            textAlign: "center",
            p: 3,
          }}
        >
          <Stack spacing={0.75} alignItems="center">
            <TableViewIcon color="action" />
            <Typography variant="subtitle2" fontWeight={700}>
              {t(resultStale ? "pivot.queryChangedRerun" : "pivot.noResultYet")}
            </Typography>
          </Stack>
        </Paper>
      )}

      {!overCellCap && displayPivot && selectedMeasure && (
        <Box sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          <PivotGrid
            model={displayPivot}
            measure={selectedMeasure}
            extraMeasures={extraMeasures}
            allTotals={allTotals}
            showSubtotals={showSubtotals}
            showGrandTotals={showGrandTotals}
            emptyCellMode={emptyCellMode}
            conditionalFormat={conditionalFormat}
            sort={pivotSort}
            onSortChange={handlePivotSortChange}
            onSortInvalid={handleInvalidPivotSort}
            onCellClick={handleCellClick}
            drillableRowDims={drillableRowDims}
            drillHierarchyNames={drillHierarchyNames}
            onRowDrill={handleHierarchyDrill}
            currency={model.data?.display_currency}
          />
        </Box>
      )}

      <DrillThroughPanel
        captions={drillCaptions}
        open={drawerOpen}
        loading={drillLoading}
        error={drillError}
        result={drillPages.page}
        incomplete={drillPages.incomplete}
        context={drillContext}
        rowDims={rowDims}
        colDims={colDims}
        pageSize={drillPageSize}
        hasPrev={drillPages.hasPrev}
        modelId={modelId ?? ""}
        scopeReady={working.ready && selectedTargetsAvailable && !!drillContext && drillContext.filters !== null && availability.allows("measure", realMeasureId(drillContext.measure))}
        disabledHierarchyReasons={Object.fromEntries(drillHierarchyOptions.map(h => [h.hierarchy_id, availability.reason("hierarchy", h.hierarchy_id)]))}
        hierarchyId={drillHierarchyId}
        hierarchyOptions={drillHierarchyOptions}
        onClose={() => { ++drillGenerationRef.current; setDrawerOpen(false); setDrillLoading(false); }}
        onLoadNextPage={drillPages.next}
        onDetailRows={drillResult || drillHierarchyOptions.length ? () => handleSelectHierarchy(null) : undefined}
        onExportAll={drillResult ? exportDrillDetails : undefined}
        onLoadPrevPage={drillPages.prev}
        onPageSizeChange={handleDrillPageSizeChange}
        onSelectHierarchy={handleSelectHierarchy}
        onDrillRow={handleDrillRow}
      />

      {drillContext && drillContext.filters !== null && <CalcDrillThroughDrawer
        captions={drillCaptions}
        open={calcDrawerOpen}
        context={drillContext}
        rowDims={rowDims}
        colDims={colDims}
        allMeasures={measures.data ?? []}
        personaId={personaId}
        scope={working.scope}
        disabledMeasureReasons={measureScopeReasons}
        scopeReady={working.ready && selectedTargetsAvailable}
        filters={drillContext.filters}
        forceLive={forceLive}
        currency={model.data?.display_currency}
        onClose={() => setCalcDrawerOpen(false)}
      />}

      <Dialog open={saveOpen} onClose={() => setSaveOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("pivot.savePivotTitle")}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ mt: 1 }}>
            <TextField
              label={t("pivot.nameLabel")}
              size="small"
              fullWidth
              value={saveName}
              onChange={(e) => setSaveName(e.target.value)}
            />
            <TextField
              label={t("pivot.descriptionOptional")}
              size="small"
              fullWidth
              value={saveDesc}
              onChange={(e) => setSaveDesc(e.target.value)}
            />
            <TextField
              label={t("pivot.sqlLabel")}
              size="small"
              fullWidth
              multiline
              minRows={3}
              maxRows={8}
              value={lastSql ?? ""}
              InputProps={{ readOnly: true, sx: { fontFamily: "monospace", fontSize: "0.85rem" } }}
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setSaveOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            disabled={!saveName.trim() || saveMutation.isPending}
            onClick={() =>
              saveMutation.mutate({
                name: saveName.trim(),
                description: saveDesc.trim() || undefined,
                query_text: (lastSql ?? "").trim(),
              })
            }
          >
            {saveMutation.isPending ? t("pivot.saving") : t("pivot.saveButton")}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={pendingPivot !== null && !pendingScopeChanged} onClose={() => setPendingPivot(null)} aria-labelledby="pivot-aggregation-review-title" maxWidth="sm" fullWidth>
        <DialogTitle id="pivot-aggregation-review-title">
          {t(pendingPivot?.reviewAggregations ? "pivot.reviewSavedAggregations" : "pivot.savedViewsTitle")}
        </DialogTitle>
        <DialogContent>
          {!legacyRecovery ? (
            <Alert severity={restoreCatalogueFetching ? "info" : "error"}>
              {t(restoreCatalogueFetching ? "measures.loading" :
                restoreCatalogueError ? "pivot.legacyMeasureCatalogueFailed" : "pivot.legacyMeasuresUnavailable")}
            </Alert>
          ) : (
            <Stack spacing={2} sx={{ pt: 1 }}>
              <Typography variant="body2">{t("pivot.reviewSavedAggregationsHelp")}</Typography>
              {legacyRecovery.choices.map(({ index, measure, agg }) => (
                <TextField
                  key={index}
                  select
                  label={t("pivot.savedAggregationColumn", { name: measure.display_name || measure.name, column: String(index + 1) })}
                  value={pendingPivot?.overrides?.[index] === agg ? agg : "AS_DEFINED"}
                  onChange={(event) => {
                    const aggOverride = event.target.value;
                    setPendingPivot(current => current && ({
                      ...current,
                      overrides: { ...current.overrides, [index]: aggOverride },
                    }));
                  }}
                >
                  <MenuItem value="AS_DEFINED">{t("pivot.agg.as_defined")}</MenuItem>
                  <MenuItem value={agg}>{t(`pivot.agg.${agg.toLowerCase()}`)}</MenuItem>
                </TextField>
              ))}
            </Stack>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setPendingPivot(null)}>{t("common.cancel")}</Button>
          {legacyRecovery && legacyRecovery.choices.length > 0 && (
            <Button variant="contained" onClick={() => {
              const selections = [...legacyRecovery.selections];
              for (const { index, agg } of legacyRecovery.choices) {
                if (pendingPivot?.overrides?.[index] === agg) {
                  selections[index] = { ...selections[index], agg };
                }
              }
              finishPendingPivot(selections);
            }}>{t("pivot.confirmSavedAggregations")}</Button>
          )}
          {!legacyRecovery && !restoreCatalogueFetching && (
            <Button variant="contained" onClick={() => {
              if (catalogueReady) void measures.refetch();
              else if (home.ready) void discovery.refetch();
              void scratchpadQuery.refetch();
            }}>{t("common.retry")}</Button>
          )}
        </DialogActions>
      </Dialog>

      <Dialog open={viewMenuOpen} onClose={() => setViewMenuOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("pivot.savedViewsTitle")}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ mt: 1 }}>
            {savedViews.length === 0 && (
              <Typography variant="body2" color="text.secondary">
                {t("pivot.noSavedViews")}
              </Typography>
            )}
            {savedViews.map((v) => (
              <Stack key={v.id} direction="row" alignItems="center" justifyContent="space-between"
                sx={{ p: 1, border: "1px solid", borderColor: "divider", borderRadius: 1, cursor: "pointer", "&:hover": { bgcolor: "action.hover" } }}
                onClick={() => handleLoadView(v)}
              >
                <Box>
                  <Stack direction="row" alignItems="center" gap={0.75}>
                    <Typography variant="body2" fontWeight={600}>{v.name}</Typography>
                    {v.is_shared && (
                      <Chip size="small" variant="outlined" color="primary"
                        label={t("pivot.sharedBadge")} sx={{ height: 18, fontSize: "0.65rem" }} />
                    )}
                  </Stack>
                  <Typography variant="caption" color="text.secondary">
                    {t("pivot.rowsColsInfo", {
                      rowsPart: t("pivot.rowsCount", { count: v.row_dim_ids.length }),
                      colsPart: t("pivot.colsCount", { count: v.col_dim_ids.length }),
                    })}
                    {!v.is_owner && ` — ${t("pivot.sharedByOwner", { owner: v.created_by })}`}
                  </Typography>
                </Box>
                {(v.is_owner || v.can_edit) && (
                  <Stack direction="row" gap={0.5} alignItems="center" onClick={(e) => e.stopPropagation()}>
                    {/* Publish/unpublish stays owner-only (F-029-22). */}
                    {v.is_owner && (
                      <Tooltip title={v.is_shared ? t("pivot.unshareTooltip") : t("pivot.shareTooltip")}>
                        <Button size="small" onClick={() => handleToggleShare(v)}>
                          {v.is_shared ? t("pivot.unshareView") : t("pivot.shareView")}
                        </Button>
                      </Tooltip>
                    )}
                    {/* Bug-5839: a modeler may delete a shared view they do not own. */}
                    {v.can_edit && (
                      <Button
                        size="small"
                        color="error"
                        onClick={() => handleDeleteView(v.id)}
                      >
                        {t("pivot.deleteView")}
                      </Button>
                    )}
                  </Stack>
                )}
              </Stack>
            ))}
            <Stack gap={0.5}>
              <Stack direction="row" gap={1} alignItems="center">
                <TextField
                  label={t("pivot.newViewName")}
                  size="small"
                  fullWidth
                  value={viewSaveName}
                  onChange={(e) => setViewSaveName(e.target.value)}
                />
                <Button
                  variant="contained"
                  size="small"
                  disabled={!viewSaveName.trim() || measureSelections.length === 0 || !selectedTargetsAvailable || viewSaveContextKey !== working.contextKey}
                  onClick={handleSaveView}
                >
                  {t("pivot.saveButton")}
                </Button>
              </Stack>
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={viewSaveShared}
                    onChange={(e) => setViewSaveShared(e.target.checked)}
                  />
                }
                label={t("pivot.shareView")}
              />
              <Typography variant="caption" color="text.secondary">
                {t("pivot.sharingHelp")}
              </Typography>
            </Stack>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setViewMenuOpen(false)}>{t("pivot.close")}</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
