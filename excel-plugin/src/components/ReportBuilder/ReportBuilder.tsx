import { previewErrorMessage, previewWarnings } from './previewMessages';
import { useState, useCallback, useMemo, useEffect, useRef } from 'react';
import {
  Box, Typography, Skeleton, Button, Chip,
  Select, MenuItem,
  Dialog, DialogTitle, DialogContent, DialogActions,
  List, ListItem, ListItemText, ListItemIcon,
  IconButton, Popover, Tooltip,
} from '@mui/material';
import WarningAmberIcon from '@mui/icons-material/WarningAmber';
import {
  SortOutlined,
} from '@mui/icons-material';
import { tokens } from '../../theme';
import SearchBar from '../common/SearchBar';
import { useMeasures, useDimensions, useHierarchies, useKpis, useNamedSets, useGlossary, useAliasMap, useFieldCompatibility, usePersonas } from '../../hooks/useModel';
import { executeQuery, discoverMembers, type PluginExecuteParams } from '../../api/queryRouter';
import { rowSecurityDeniedAll } from '../../utils/rowSecurity';
import { useToast } from '../Toast/ToastProvider';
import { useConfirm } from '../Confirm/ConfirmProvider';
import { useExcel } from '../../hooks/useExcel';
import type { ReportTemplate } from '../../utils/reportTemplates';
import { ApiError, formatApiError } from '../../api/client';
import { isTextualType, worksheetColumnTypes, type WorksheetColumnType, type WorksheetValue } from '../../utils/dataTypes';
import { TESSALLITE_CONNECTION_NAME } from '../../utils/excelFormulas';
import { checkNativeConnection, paneNativeConnection, readNativeConnection } from '../../utils/nativeConnection';
import { ChartSeriesLimitError, reportChartAnnotation, hasChartColumnRoles } from '../../utils/excelCharts';
import { refreshCustomFunctionValues } from '../../functions';
import { refreshTables, buildRefreshDetailRows, type RefreshDetailRow } from '../../utils/tableRefresh';
import RefreshDetailsPanel from './RefreshDetailsPanel';
import { getInsertMode } from '../../utils/storage';
import { ReportQueryError, buildMeasureFilters, buildZoneQuery, buildLocalPivotFieldMapping, buildLocalPivotQuery, evaluateNamedSetZoneGate, resolveNamedSetDimension, resolveZoneAxes, pivotZoneResult, resolveZoneItemName, planKpiZoneAdd, planKpiZoneRemove, unsafeLocalPivotMeasures, DuplicatePivotCoordinateError, CrossTabTooLargeError, CROSS_TAB_LIMITS } from '../../utils/zoneQuery';
import { planStaticMeasureInsert, staticKpiCellValue, kpiWorksheetFailure, zoneResultMeta, tableResultStatus, runRefreshValues } from '../../utils/reportBuilderActions';
import { canInsertLocalPivot } from '../../utils/resultCompleteness';
import type { ResultMeta } from '@tessallite/shared-ui';
import { describeMeasureFormulaInsertResult, describeKpiFormulaInsertResult, describeChartInsertResult, describeTableInsertResult, planKpiInsertAction, planKpiCubeEligibility, type KpiFormulaRouteReason } from '../../utils/measureFormulaInsert';
import { worksheetDrillScope, buildTableDrillMetadata, resultDrillColumns, type DrillCoordinates, type DrillResultColumn } from '../../utils/drillMetadata';
import { buildScorecardPayload } from '../../utils/kpiScorecard';
import { evaluateZoneFieldCompatibility, formatZoneCompatibilityMessages, selectedCompatibilityIds } from '../../utils/fieldCompatibility';
import type { WorkingScope, Kpi, NamedSet, Hierarchy, HierarchyLevel, SemanticQuery, ExecuteResponse, DiscoverMembersResponse, PluginRouteTrace } from '../../types/tessallite';
import { checkStaleEntities, updateManifestStatuses, trackEntityUsage, type StaleEntity } from '../../utils/workbookMetadata';
import { reportNamedSetUsage, reportKpiUsage, previewNamedSet, getHierarchyDetail, evaluateKpiBatch } from '../../api/modelService';
import ZoneMappingGrid from './ZoneMappingGrid';
import type { ZoneItem } from './ZoneMappingGrid';
import type { Zone } from '../../types/tessallite';
import MeasureLibrary from './MeasureLibrary';
import DimensionLibrary from './DimensionLibrary';
import HierarchyLibrary from './HierarchyLibrary';
import KpiLibrary from './KpiLibrary';
import NamedSetLibrary from './NamedSetLibrary';
import TemplatePicker from './TemplatePicker';
import CubeFormulaWizard from '../CubeFunctions/CubeFormulaWizard';
import LiveConnectionWizard from '../Connection/LiveConnectionWizard';
import TraceModal from '../QueryTrace/TraceModal';
import { logError } from '../../utils/diagnostics';
import { strings, templates } from '../../i18n/strings';

interface ExecuteZoneQueryOptions {
  captureDrillCoordinates?: boolean;
  chart?: boolean;
  /** Build the flat local-PivotTable source query (filter-zone slicers as columns). */
  localPivot?: boolean;
}

interface ZoneQueryResult {
  headers: string[];
  rows: WorksheetValue[][];
  columnTypes: (WorksheetColumnType | undefined)[];
  annotation?: ExecuteResponse['annotation'];
  query: SemanticQuery;
  pivoted: boolean;
  /** Role and originating field of each column in `headers`. */
  columns: DrillResultColumn[];
  drillCoordinates?: DrillCoordinates;
  drillScope: ReturnType<typeof worksheetDrillScope>;
  /** Full matching population, for worksheet tables and PivotTables. */
  populationMeta: ResultMeta;
  requestedResultComplete: boolean;
  ranking?: { limit: number };
  /** Typed result coordinates aligned with `rows`, for a chart over a flat result. */
  chartRows?: unknown[][];
}

interface ReportBuilderProps {
  projectId: string;
  modelId: string;
  serverUrl: string;
  personaId?: string | null;
  personaSlug?: string | null;
  scope?: WorkingScope;
  modelsList?: { id: string; name: string; slug?: string; display_currency?: string }[];
  /** Tenant and project slugs that qualify the live XMLA catalogue name. */
  tenantSlug: string;
  projectSlug: string;
}

// Bug-10181: every message of one Refresh sheet data run shares this key, so
// the outcome replaces "Refreshing tables..." instead of standing beside it.
const SHEET_REFRESH_TOAST = { key: 'report-builder-refresh-sheet-data' } as const;

export default function ReportBuilder({ projectId, modelId, serverUrl, personaId, personaSlug, modelsList, scope, tenantSlug, projectSlug }: ReportBuilderProps) {
  const contextKey = JSON.stringify([projectId, modelId, personaId, scope]);
  const currentContext = useRef(contextKey);
  currentContext.current = contextKey;
  useEffect(() => {
    currentContext.current = contextKey;
    return () => { currentContext.current = ''; };
  }, [contextKey]);
  const isCurrent = useCallback(() => currentContext.current === contextKey, [contextKey]);
  const { showToast } = useToast();
  const handleBusy = useCallback(() => showToast(strings.toasts.excelBusy, 'info'), [showToast]);
  // R3 (alert-mechanism audit, 2026-08-25): a styled confirm dialog instead
  // of useExcel's native window.confirm() fallback.
  const confirm = useConfirm();
  const {
    insertTable: excelInsertTable, insertFormula, insertFormulaWithAddress, insertLiteral, insertChart: excelInsertChart,
    insertLocalPivot: excelInsertLocalPivot, insertNamedSetAsFormulas, insertKpiFormulas,
    insertKpiFullRow, insertKpiValueOnly, insertKpiStatusOnly,
    insertKpiValueFormula, insertMeasureAsFormula, insertKpiScorecard,
  } = useExcel(confirm, handleBusy, modelId);

  const { data: measures, isLoading: measuresLoading } = useMeasures(projectId, modelId, personaId, scope);
  const { data: dimensions, isLoading: dimsLoading } = useDimensions(projectId, modelId, personaId, scope);
  const { data: hierarchies, isLoading: hierLoading } = useHierarchies(projectId, modelId, personaId, scope);
  const { data: kpis, isLoading: kpisLoading } = useKpis(projectId, modelId, personaId, scope);
  const { data: namedSets, isLoading: namedSetsLoading } = useNamedSets(projectId, modelId, personaId, scope);
  const { data: glossary } = useGlossary(projectId, modelId, personaId, scope);
  // Bug-7396: resolve display names for the Query Trace modal so it never
  // shows the raw model/persona UUIDs (personas query key/cache is shared
  // with usePersonaFiltered in App.tsx — no extra network call).
  const { data: personas } = usePersonas(projectId, modelId, personaId, scope);
  // The service can choose a persona the pane did not select, so look it up by id.
  const personaLabel = useCallback(
    (id?: string | null) => (id ? personas?.find(p => p.id === id)?.name : undefined),
    [personas],
  );
  const traceModelName = useMemo(
    () => modelsList?.find((m) => m.id === modelId)?.name ?? null,
    [modelsList, modelId],
  );
  const tracePersonaName = useMemo(
    () => (personaId ? personas?.find((p) => p.id === personaId)?.name ?? null : null),
    [personas, personaId],
  );
  const { data: aliasMap } = useAliasMap(projectId, modelId, personaId, scope);

  const [search, setSearch] = useState('');
  const [certifiedOnly, setCertifiedOnly] = useState(false);

  // F-025-24: a real debounce. The previous code called setDebouncedSearch(v)
  // synchronously with setSearch(v) in the SearchBar onChange, so every
  // keystroke re-filtered immediately — the "debounced" name was a lie. Now the
  // input updates `search` on each keystroke and `debouncedSearch` (which all
  // the filtering memos depend on) only catches up 200 ms after typing stops.
  const [debouncedSearch, setDebouncedSearch] = useState('');

  useEffect(() => {
    const t = setTimeout(() => setDebouncedSearch(search), 200);
    return () => clearTimeout(t);
  }, [search]);

  const [zoneItems, setZoneItems] = useState<ZoneItem[]>([]);
  const selectedMeasureIds = useMemo(
    () => zoneItems.filter(i => i.zone === 'values').map(i => i.id),
    [zoneItems],
  );

  // F-025-27: optional result sort. Empty field = no explicit ordering.
  const [sortField, setSortField] = useState<string>('');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');
  const [sortAnchorEl, setSortAnchorEl] = useState<HTMLElement | null>(null);

  const [topN, setTopN] = useState<{ limit: number; dimensionId: string; measureId: string } | null>(null);
  const refreshValuesInFlight = useRef(false);
  const [refreshValuesPending, setRefreshValuesPending] = useState(false);

  const [measuresExpanded, setMeasuresExpanded] = useState(false);
  const [dimsExpanded, setDimsExpanded] = useState(false);
  const [hierExpanded, setHierExpanded] = useState(false);
  const [kpisExpanded, setKpisExpanded] = useState(false);
  const [namedSetsExpanded, setNamedSetsExpanded] = useState(false);

  const [templatesOpen, setTemplatesOpen] = useState(false);
  const [cubeWizardOpen, setCubeWizardOpen] = useState(false);
  const [connWizardOpen, setConnWizardOpen] = useState(false);
  const [traceOpen, setTraceOpen] = useState(false);
  const [lastQuery, setLastQuery] = useState<SemanticQuery | null>(null);
  // F-025-20: the route decision (aggregate/pocket/source + rewritten SQL) of
  // the most recent execution, shown in the Query Trace modal.
  const [lastRoute, setLastRoute] = useState<PluginRouteTrace | null>(null);
  const [staleDialogEntries, setStaleDialogEntries] = useState<StaleEntity[]>([]);
  const pendingStaleUpdate = useRef<{ entities: { id: string; type: 'named_set' | 'kpi'; certification_status: string; updated_at?: string }[]; skipKeys: Set<string>; modelId: string } | null>(null);

  const previewSelection = useRef<{ dimId: string } | null>(null);
  const [memberPreviewDimId, setMemberPreviewDimId] = useState<string | null>(null);
  const [memberPreview, setMemberPreview] = useState<DiscoverMembersResponse | null>(null);
  const [membersPreviewLoading, setMembersPreviewLoading] = useState(false);

  const closeMemberPreview = useCallback(() => {
    previewSelection.current = null;
    setMemberPreviewDimId(null);
    setMemberPreview(null);
    setMembersPreviewLoading(false);
  }, []);

  // F-025-05: reset all model-owned report state whenever the governed context
  // identity changes — not only on persona change. The previous dependency list
  // ([personaId]) missed the two catalogue-identity changes (project/model), and
  // a model switch commonly leaves persona null, so the reset never ran. Stale
  // zone IDs then resolved against the new model's catalogue, producing a report
  // that looks configured but silently drops fields or fails on execution.
  // Member-preview, sort direction, and the last-query/route previews are all
  // model-scoped and must clear with the rest. Placed after every referenced
  // state declaration to avoid a temporal-dead-zone reference.
  useEffect(() => {
    setZoneItems([]);
    setSortField('');
    setSortDir('desc');
    setTopN(null);
    closeMemberPreview();
    setLastQuery(null);
    setLastRoute(null);
  }, [contextKey, closeMemberPreview]);

  const handlePreviewMembers = useCallback(async (dimId: string) => {
    if (!isCurrent()) return;
    if (previewSelection.current?.dimId === dimId) {
      closeMemberPreview();
      return;
    }
    const selection = { dimId };
    previewSelection.current = selection;
    setMemberPreviewDimId(dimId);
    setMemberPreview(null);
    setMembersPreviewLoading(true);

    const ownsPreview = () => isCurrent() && previewSelection.current === selection;
    try {
      const dim = dimensions?.find(d => d.id === dimId);
      const result = await discoverMembers(modelId, dim?.name ?? dimId, personaId || undefined, scope);
      if (!ownsPreview()) return;
      if (rowSecurityDeniedAll(result)) {
        showToast(strings.toasts.queryRowSecurityDenied, 'warning');
        return;
      }
      setMemberPreview(result);
    } catch {
      if (ownsPreview()) showToast(strings.toasts.couldNotLoadMembers, 'error');
    } finally {
      if (ownsPreview()) setMembersPreviewLoading(false);
    }
  }, [showToast, dimensions, modelId, personaId, scope, isCurrent, closeMemberPreview]);

  const glossarySynonyms = useMemo(() => {
    const map = new Map<string, string[]>();
    if (glossary) {
      for (const entry of glossary) {
        for (const syn of entry.synonyms) {
          const arr = map.get(entry.term) || [];
          arr.push(syn.toLowerCase());
          map.set(entry.term, arr);
        }
      }
    }
    return map;
  }, [glossary]);

  const aliasLookup = useMemo(() => {
    const byCanonical = new Map<string, string[]>();
    if (aliasMap) {
      for (const entry of aliasMap) {
        const arr = byCanonical.get(entry.canonical.toLowerCase()) || [];
        arr.push(entry.alias.toLowerCase());
        byCanonical.set(entry.canonical.toLowerCase(), arr);
      }
    }
    return byCanonical;
  }, [aliasMap]);

  const filterBySearch = useCallback(<T extends { display_name: string; name?: string; effective_description?: string; description?: string; display_folder?: string }>(items: T[] | undefined): T[] => {
    if (!items) return [];
    if (!debouncedSearch.trim()) return items;
    const q = debouncedSearch.toLowerCase();
    return items.filter(item => {
      if (
        (item.display_name?.toLowerCase().includes(q)) ||
        (item.name?.toLowerCase().includes(q)) ||
        (item.effective_description?.toLowerCase().includes(q)) ||
        (item.description?.toLowerCase().includes(q)) ||
        (item.display_folder?.toLowerCase().includes(q))
      ) return true;
      const syns = glossarySynonyms.get(item.display_name);
      if (syns?.some(s => s.includes(q))) return true;
      const aliases = aliasLookup.get(item.name?.toLowerCase() ?? '') ?? aliasLookup.get(item.display_name.toLowerCase());
      if (aliases?.some(a => a.includes(q))) return true;
      return false;
    });
  }, [debouncedSearch, glossarySynonyms, aliasLookup]);

  const filteredMeasures = useMemo(() => filterBySearch(measures), [measures, filterBySearch]);
  const filteredDimensions = useMemo(() => filterBySearch(dimensions), [dimensions, filterBySearch]);
  const compatibilityDimensionIds = useMemo(
    () => (dimensions || []).map(d => d.id),
    [dimensions],
  );
  const compatibilityMeasureFilters = useMemo(
    () => buildMeasureFilters(zoneItems, { measures }),
    [zoneItems, measures],
  );
  const compatibilityMeasureIds = useMemo(
    () => selectedCompatibilityIds(zoneItems, dimensions || []).queryMeasureIds,
    [zoneItems, dimensions],
  );
  const fieldCompatibility = useFieldCompatibility(
    projectId,
    modelId,
    personaId,
    compatibilityMeasureIds,
    compatibilityDimensionIds,
    scope,
    selectedCompatibilityIds(zoneItems.filter(item => item.zone !== 'filters'), dimensions || []).dimensionIds,
    selectedCompatibilityIds(zoneItems.filter(item => item.zone === 'filters'), dimensions || []).dimensionIds,
    compatibilityMeasureFilters,
  );
  const zoneCompatibility = useMemo(
    () => evaluateZoneFieldCompatibility({
      items: zoneItems,
      dimensions: dimensions || [],
      matrix: fieldCompatibility.data,
    }),
    [zoneItems, dimensions, fieldCompatibility.data],
  );
  const compatibilityMessages = useMemo(
    () => formatZoneCompatibilityMessages(zoneCompatibility),
    [zoneCompatibility],
  );
  const compatibilityBlockedReason = zoneCompatibility.blocking
    ? strings.reportBuilder.removeIncompatibleTable
    : null;

  const filteredKpis = useMemo(() => {
    if (!kpis) return [];
    let result = kpis;
    if (certifiedOnly) {
      result = result.filter((k: Kpi) => k.certification_status === 'certified');
    }
    if (!debouncedSearch.trim()) return result;
    const q = debouncedSearch.toLowerCase();
    return result.filter((k: Kpi) =>
      (k.display_name?.toLowerCase().includes(q)) ||
      (k.name?.toLowerCase().includes(q)) ||
      (k.description?.toLowerCase().includes(q)) ||
      (k.display_folder?.toLowerCase().includes(q))
    );
  }, [kpis, debouncedSearch, certifiedOnly]);

  const filteredNamedSets = useMemo(() => {
    if (!namedSets) return [];
    let result = namedSets;
    if (certifiedOnly) {
      result = result.filter((ns: NamedSet) => ns.certification_status === 'certified');
    }
    if (!debouncedSearch.trim()) return result;
    const q = debouncedSearch.toLowerCase();
    return result.filter((ns: NamedSet) =>
      (ns.display_name?.toLowerCase().includes(q)) ||
      (ns.name?.toLowerCase().includes(q)) ||
      (ns.description?.toLowerCase().includes(q)) ||
      (ns.display_folder?.toLowerCase().includes(q))
    );
  }, [namedSets, debouncedSearch, certifiedOnly]);

  const addToZone = useCallback((id: string, name: string, zone: Zone, dataType?: string, kpiId?: string) => {
    setZoneItems(prev => {
      const exists = prev.find(i => i.id === id && i.zone === zone);
      if (exists) {
        if (!kpiId || exists.kpiIds?.includes(kpiId)) return prev;
        return prev.map(item => item === exists ? {
          ...item,
          standalone: item.standalone ?? !item.kpiIds,
          kpiIds: [...(item.kpiIds ?? []), kpiId],
        } : item);
      }
      if (kpiId) return [...prev, { id, name, zone, kpiIds: [kpiId] }];
      // Bug-1062: carry the dimension's physical data_type so the filter dialog
      // can gate gt/lt by semantic category (date/text gt is server-valid).
      return [...prev, { id, name, zone, data_type: dataType }];
    });
  }, []);

  // F-025-11: add a named-set or hierarchy-level item that resolves to a
  // bindable dimension (and, for named sets, a member-key list) instead of an
  // unbindable UUID token.
  // A list or hierarchy is resolved by the service before its chip appears. An
  // insert in between would leave it out of a result marked complete.
  const [pendingAdds, setPendingAdds] = useState(0);

  const addResolvedToZone = useCallback((item: ZoneItem) => {
    setZoneItems(prev => {
      const exists = prev.find(i => i.id === item.id && i.zone === item.zone);
      if (exists) return prev;
      return [...prev, item];
    });
  }, []);

  const updateFilterItem = useCallback((id: string, operator: string, values: string[]) => {
    // Bug-6358: only the filter-zone item is edited. Filter chips are the sole
    // editable zone, so a field placed on an axis AND as a filter must not have
    // its axis chip mutated when its filter is edited.
    setZoneItems(prev => prev.map(i =>
      i.id === id && i.zone === 'filters' ? { ...i, operator, values } : i,
    ));
  }, []);

  const removeFromZone = useCallback((id: string, zone: Zone) => {
    // Bug-6358: zone-qualified removal — the same id can exist in multiple
    // zones; only the targeted zone's item is removed.
    setZoneItems(prev => {
      const removed = prev.find(i => i.id === id && i.zone === zone);
      const remaining = prev.filter(i => i !== removed);
      return removed?.kpiIds?.length ? planKpiZoneRemove(remaining, removed.kpiIds) : remaining;
    });
    setTopN(current => {
      if ((zone === 'rows' && current?.dimensionId === id)
        || (zone === 'values' && current?.measureId === id)) return null;
      return current;
    });
  }, []);

  const clearZones = useCallback(() => {
    setZoneItems([]);
    setTopN(null);
  }, []);

  // The connection a native CUBE formula inserted now needs, so that it shows
  // the selected model, persona and fact group (utils/nativeConnection.ts).
  const paneConnection = useMemo(() => paneNativeConnection({
    serverUrl, tenantSlug: tenantSlug || '', projectSlug: projectSlug || '',
    modelSlug: modelsList?.find(m => m.id === modelId)?.slug || '', personaSlug, modelId, personaId, scope,
  }), [serverUrl, tenantSlug, projectSlug, modelsList, modelId, personaSlug, personaId, scope]);
  const nativeTarget = paneConnection.target;
  const xmlaCatalog = nativeTarget.catalog;

  const executeZoneQuery = useCallback(async (options: ExecuteZoneQueryOptions = {}): Promise<ZoneQueryResult | null> => {
    if (!isCurrent()) return null;
    // F-025-11: named-set and hierarchy-level items bind via their resolved
    // dimension (+ member-key `in` filter for named sets), never their raw UUID
    // token. buildZoneQuery is the single, unit-tested translation.
    // F-025-27: pass the optional sort selection through to the query-router's
    // order_by. buildZoneQuery drops the field if it is not in the query.
    const order = sortField ? { [sortField]: sortDir } : undefined;
    const baseQuery = buildZoneQuery(zoneItems, { measures, dimensions }, undefined, order);
    if (!baseQuery) return null;
    let query = baseQuery;
    if (options.localPivot) {
      const plan = buildLocalPivotQuery(baseQuery, zoneItems, { measures, dimensions });
      if (!plan.ok) {
        showToast(strings.toasts.localPivotMeasureFilterGrain, 'warning');
        return null;
      }
      query = plan.query;
    }
    const rankingMeasure = topN && measures?.find(measure => measure.id === topN.measureId)?.name;
    const [firstSort] = Object.entries(query.order ?? {});
    const rankingLimit = topN && rankingMeasure && query.measures?.includes(rankingMeasure)
      && firstSort?.[0] === rankingMeasure && firstSort[1] === 'desc' ? topN.limit : undefined;
    if (rankingLimit !== undefined) query = { ...query, limit: rankingLimit, limitIsUserRequested: true };

    setLastQuery(query);

    const pluginParams: PluginExecuteParams = {
      projectId,
      modelId,
      personaId: personaId || undefined,
      ...scope,
    };

    try {
      const result = await executeQuery(query, pluginParams);
      if (!isCurrent()) return null;
      // F-025-20: capture the route trace even when the result is empty.
      setLastRoute(result.route ?? null);
      // Bug-8453 / R3 finding S-1: a row-security deny-all returns HTTP 200
      // with no rows (or, for a COUNT-shaped measure, a row containing 0).
      // Inserting that into a workbook -- or reporting it as "no results" --
      // puts a permissions artefact in front of a business user as if it were
      // a measurement. Checked BEFORE the empty-result branch, and independent
      // of row count, because a denial can return a row.
      if (rowSecurityDeniedAll(result)) {
        showToast(strings.toasts.queryRowSecurityDenied, 'warning');
        return null;
      }
      if (!result.data || result.data.length === 0) {
        showToast(strings.toasts.queryNoResults, 'info');
        return null;
      }

      const populationMeta = zoneResultMeta(result);
      const requestedResultComplete = populationMeta.completeness === 'complete'
        || (query.limitIsUserRequested === true
          && result.data.length === query.limit
          && result.result_meta?.limit_source === 'user_requested'
          && result.result_meta.user_requested_limit === query.limit
          && result.result_meta.completeness === 'complete'
          && result.result_meta.overflow === false);
      if (populationMeta.completeness === 'partial' && !requestedResultComplete) {
        showToast(templates.toasts.resultTruncated(populationMeta.rows_returned ?? result.data.length), 'warning');
      }

      // F-025-15: the query-router always returns a flat grouped result. Table
      // and chart inserts pivot the Columns zone client-side. Local PivotTable
      // insertion deliberately leaves the grouped result flat so Excel's native
      // PivotTable receives row, column, filter and value fields as columns.
      const { rowDimNames, colDimNames } = resolveZoneAxes(zoneItems, { measures, dimensions });
      // Keep ranked chart rows flat so the chart gets each governed column role.
      const rankedChart = options.chart && rankingLimit !== undefined;
      const shouldPivotColumns = !options.localPivot && !rankedChart;
      const flatDimNames = query.dimensions || [];
      const resultDimensions = shouldPivotColumns ? rowDimNames : flatDimNames;
      const measureKeys = result.annotation
        ? Object.keys(result.annotation.measures || {})
        : query.measures || [];
      // Build the title map (technical key -> friendly header) from the
      // annotation; fall back to the key itself.
      const titles: Record<string, string> = {};
      if (result.annotation) {
        for (const [k, m] of Object.entries(result.annotation.measures || {})) titles[k] = m.title;
        for (const [k, d] of Object.entries(result.annotation.dimensions || {})) titles[k] = d.title;
      }
      const flatKeys = [...resultDimensions, ...measureKeys];
      const dimensionTypes: Record<string, string | undefined> = {};
      for (const key of colDimNames) {
        dimensionTypes[key] = result.annotation?.dimensions?.[key]?.type
          ?? result.annotation?.timeDimensions?.[key]?.type
          ?? dimensions?.find(dimension => dimension.name === key)?.data_type;
      }
      const { headers, rows, columns } = pivotZoneResult(
        result.data,
        resultDimensions,
        shouldPivotColumns ? colDimNames : [],
        measureKeys,
        titles,
        // A cross-tab, chart or PivotTable needs one distinct cell per row member.
        options.chart || options.localPivot || (shouldPivotColumns && colDimNames.length > 0)
          ? { nullLabel: strings.provenance.nullMember, emptyLabel: strings.provenance.emptyMember }
          : undefined,
        query.order,
        dimensionTypes,
      );

      const columnTypes = worksheetColumnTypes(resultDimensions, result.annotation);
      const pivoted = shouldPivotColumns && colDimNames.length > 0;
      const drillCoordinates = options.captureDrillCoordinates && !pivoted
        ? { columns: resultDrillColumns(flatKeys, result.annotation, result.result_meta?.column_roles), rows: result.data }
        : undefined;
      // Excel requires unique table headers. Keep the semantic keys when two
      // friendly titles would make the worksheet's drill maps ambiguous.
      const duplicateTitles = drillCoordinates
        && new Set(headers.map(header => header.toLowerCase())).size !== headers.length;
      return {
        headers: duplicateTitles ? flatKeys : headers,
        rows, columnTypes, annotation: result.annotation, query, pivoted, drillCoordinates,
        drillScope: worksheetDrillScope(result.query),
        columns: options.chart && !pivoted
          ? resultDrillColumns(flatKeys, result.annotation, result.result_meta?.column_roles)
          : columns,
        populationMeta, requestedResultComplete,
        ranking: rankedChart ? { limit: rankingLimit } : undefined,
        // Charts group members by their typed values; a pivoted cross-tab is
        // already one row per member and has no aligned flat coordinates.
        chartRows: options.chart && !pivoted ? result.data.map(row => flatKeys.map(key => row[key])) : undefined,
      };
    } catch (e) {
      if (e instanceof DuplicatePivotCoordinateError) {
        showToast(strings.toasts.crossTabDuplicateCoordinate, 'error');
      } else if (e instanceof CrossTabTooLargeError) {
        showToast(
          templates.toasts.crossTabTooLarge(e.shape.rows, e.shape.columns, CROSS_TAB_LIMITS.MAX_COLUMNS),
          'error',
        );
      } else if (e instanceof ReportQueryError) {
        showToast(e.message, 'error');
      } else if (e instanceof ApiError) {
        showToast(formatApiError(e), 'error');
      } else {
        showToast(strings.toasts.queryExecutionFailed, 'error');
      }
      return null;
    }
  }, [zoneItems, measures, dimensions, showToast, projectId, modelId, personaId, sortField, sortDir, topN, scope, isCurrent]);

  const handleInsertTable = useCallback(async () => {
    if (!isCurrent()) return;
    if (zoneCompatibility.blocking) {
      showToast(compatibilityBlockedReason || strings.reportBuilder.removeIncompatibleTable, 'warning');
      return;
    }
    const result = await executeZoneQuery({ captureDrillCoordinates: true });
    if (!result) return;
    // Bug-6362: build the drill provenance via the single source of truth
    // (buildTableDrillMetadata) rather than an inline near-duplicate. It resolves
    // the annotation measure NAME -> measure UUID (drill routes take a UUID path
    // param; F-025-06) and covers time dimensions too.
    // Per-cell drill maps are omitted for a pivoted cross-tab
    // because its composite headers ("Q1 — Revenue") have no 1:1 title mapping
    // (F-025-15); its member columns still take their measure's format.
    const drill = buildTableDrillMetadata(result.annotation, result.drillCoordinates?.columns ?? result.columns, result.headers, measures);
    const { formatTokens, numberFormats } = drill;
    const measureColumns: Record<string, string> = result.pivoted ? {} : drill.measureColumns;
    const dimensionColumns: Record<string, string> = result.pivoted ? {} : drill.dimensionColumns;
    try {
      // Bug-6735: pass useActiveCell so the table starts at the user's
      // selected cell instead of A1. All other insert paths (KPI formulas,
      // measure formulas, named-set formulas) already honour the active cell
      // via `context.workbook.getSelectedRange()`. The table path was the
      // inconsistent outlier, placing tables at (0,0) regardless of where
      // the user's cursor sat.
      const tableResult = await excelInsertTable(result.headers, result.rows, { useActiveCell: true }, {
        projectId, modelId, ...result.drillScope,
        // F-025-23: friendly labels for the provenance footer.
        modelLabel: modelsList?.find(m => m.id === modelId)?.name,
        personaLabel: personaLabel(result.drillScope.personaId),
        formatTokens,
        numberFormats,
        columnTypes: result.columnTypes,
        // Bug-7189 / Bug-6660: money columns use the model's currency.
        currency: modelsList?.find(m => m.id === modelId)?.display_currency,
        semanticQuery: JSON.stringify(result.query),
        columnHeaders: result.headers,
        measureColumns: Object.keys(measureColumns).length > 0 ? measureColumns : undefined,
        dimensionColumns: Object.keys(dimensionColumns).length > 0 ? dimensionColumns : undefined,
        drillCoordinates: result.drillCoordinates,
        dimensionIdentities: !result.pivoted && Object.keys(drill.dimensionIdentities).length > 0
          ? drill.dimensionIdentities : undefined,
        // Bug-10302: record WHY a cross-tab carries no maps, so the drill button
        // states the real limit (composite headers, F-025-15) instead of the
        // generic "no resolvable measure id", which reads like a defect.
        drillUnavailableReason: result.pivoted ? 'pivoted_cross_tab' : undefined,
        // BA-04: persistent completeness status beside the inserted table.
        ...tableResultStatus(result.populationMeta, result.rows.length, { showRequestedLimit: true }),
      });
      // Bug-6737: the toast is decided from the ACTUAL insert outcome, not
      // a blanket try/catch. A post-step failure (metadata/footer) after a
      // successful write shows a warning stating the table was inserted,
      // never "Insert failed".
      const toastCall = describeTableInsertResult(tableResult.address !== null, result.rows.length, tableResult.postStepWarning, tableResult.blocked);
      if (toastCall) showToast(toastCall.message, toastCall.severity);
    } catch (e) {
      showToast(strings.toasts.insertFailed, 'error');
    }
  }, [executeZoneQuery, excelInsertTable, showToast, projectId, modelId, personaId, personaLabel, measures, zoneCompatibility.blocking, compatibilityBlockedReason, scope, isCurrent]);

  // Bug-6733: chart insert toast is decided from the actual insert outcome,
  // not a blanket try/catch that conflates a post-step axis-formatting error
  // with a genuine chart creation failure. describeChartInsertResult is the
  // pure helper (same pattern as Bug-6709's describeMeasureFormulaInsertResult).
  const handleInsertChart = useCallback(async () => {
    if (!isCurrent()) return;
    if (zoneCompatibility.blocking) {
      showToast(compatibilityBlockedReason || strings.reportBuilder.removeIncompatibleChart, 'warning');
      return;
    }
    const result = await executeZoneQuery({ chart: true });
    if (!result) return;
    if (!result.requestedResultComplete) {
      showToast(strings.toasts.resultCompletenessRequired, 'warning');
      return;
    }
    try {
      const chartAnnotation = reportChartAnnotation(result.annotation, result.headers, result.columns, result.pivoted);
      if (!hasChartColumnRoles(result.headers, chartAnnotation)) {
        showToast(strings.toasts.chartColumnRolesRequired, 'warning');
        return;
      }
      const chartResult = await excelInsertChart(
        result.headers, result.rows, undefined, chartAnnotation, result.columnTypes,
        result.ranking && {
          title: templates.reportBuilder.topNLimit(result.ranking.limit),
          provenance: {
            modelId, personaId: personaId || undefined,
            modelLabel: modelsList?.find(m => m.id === modelId)?.name,
            personaLabel: personaLabel(personaId),
            semanticQuery: JSON.stringify(result.query),
            ...tableResultStatus(result.populationMeta, result.rows.length, { showRequestedLimit: true }),
          },
        },
        result.chartRows,
      );
      const toastCall = describeChartInsertResult(chartResult.address !== null, chartResult.postStepWarning);
      if (toastCall) showToast(toastCall.message, toastCall.severity);
    } catch (e) {
      if (e instanceof ChartSeriesLimitError) {
        showToast(templates.toasts.chartSeriesLimit(e.seriesCount, e.maxSeries), 'warning');
      } else {
        showToast(strings.toasts.chartCreationFailed, 'error');
      }
    }
  }, [executeZoneQuery, excelInsertChart, showToast, zoneCompatibility.blocking, compatibilityBlockedReason, modelId, modelsList, personaId, personaLabel, isCurrent]);

  const handleInsertLocalPivot = useCallback(async () => {
    if (!isCurrent()) return;
    if (zoneCompatibility.blocking) {
      showToast(compatibilityBlockedReason || strings.reportBuilder.removeIncompatiblePivot, 'warning');
      return;
    }
    const unsafeMeasures = unsafeLocalPivotMeasures(zoneItems, measures);
    if (unsafeMeasures.length > 0) {
      showToast(
        templates.toasts.localPivotUnsafeMeasures(
          unsafeMeasures.map(m => m.display_name || m.name),
        ),
        'warning',
      );
      return;
    }
    const result = await executeZoneQuery({ localPivot: true });
    if (!result) return;
    // BA-04: additive measures are necessary but not sufficient. Excel sums
    // whatever backing rows it is given, so the population must be complete.
    if (!canInsertLocalPivot(result.populationMeta)) {
      showToast(strings.toasts.resultCompletenessRequired, 'warning');
      return;
    }
    try {
      const mapping = buildLocalPivotFieldMapping(zoneItems, { measures, dimensions }, result.annotation);
      const { formatTokens, numberFormats } = buildTableDrillMetadata(
        result.annotation, result.drillCoordinates?.columns ?? result.columns, result.headers, measures);
      await excelInsertLocalPivot(result.headers, result.rows, mapping, result.annotation, result.columnTypes, undefined, {
        formatTokens, numberFormats,
        currency: modelsList?.find(m => m.id === modelId)?.display_currency,
      });
      showToast(strings.toasts.pivotCreated, 'success');
    } catch (e) {
      // Bug-6909: classify PivotTable insertion failures instead of collapsing
      // every error into the single "requires Excel 2019+" message.
      const errMsg = e instanceof Error ? e.message : String(e);
      logError(`PivotTable insertion failed: ${errMsg}`);
      if (/not.*support|not.*implement|not.*function|GeneralException/i.test(errMsg)) {
        showToast(strings.toasts.pivotInsertFailedCompat, 'error');
      } else if (/mapping|field|range|source/i.test(errMsg)) {
        showToast(strings.toasts.pivotInsertFailedMapping, 'error');
      } else {
        showToast(strings.toasts.pivotInsertFailedGeneric, 'error');
      }
    }
  }, [executeZoneQuery, excelInsertLocalPivot, showToast, zoneCompatibility.blocking, compatibilityBlockedReason, zoneItems, measures, dimensions, modelsList, modelId, isCurrent]);

  // A template fills the zones from the model. The library's search only narrows
  // what the library shows.
  const templateMeasures = useMemo(() => measures ?? [], [measures]);
  const handleTemplateSelect = useCallback((template: ReportTemplate) => {
    clearZones();

    if (template.id === 'time-series') {
      const timeDim = dimensions?.find(d => d.is_time_dimension);
      if (timeDim) addToZone(timeDim.id, timeDim.display_name, 'rows');
      templateMeasures.forEach((m, i) => { if (i < 2) addToZone(m.id, m.display_name, 'values'); });
    } else if (template.id === 'top-n') {
      const catDim = dimensions?.find(d => !d.is_time_dimension && isTextualType(d.data_type));
      if (catDim) addToZone(catDim.id, catDim.display_name, 'rows');
      const topMeasure = templateMeasures[0];
      if (topMeasure) {
        addToZone(topMeasure.id, topMeasure.display_name, 'values');
        // Bug-6365: the Top N Breakdown template must actually rank and cap. Sort
        // by the primary measure descending and lower the row limit to the
        // template's topN, so the result is a real top-N leaderboard rather than
        // an unranked, unbounded list. `topMeasure.name` is the technical field
        // name the query-router's order_by expects.
        setSortField(topMeasure.name);
        setSortDir('desc');
        if (catDim && template.topN) {
          setTopN({ limit: template.topN, dimensionId: catDim.id, measureId: topMeasure.id });
        }
      }
    } else if (template.id === 'categorical') {
      const catDim = dimensions?.find(d => !d.is_time_dimension && isTextualType(d.data_type));
      if (catDim) addToZone(catDim.id, catDim.display_name, 'rows');
      if (templateMeasures[0]) addToZone(templateMeasures[0].id, templateMeasures[0].display_name, 'values');
    } else if (template.id === 'period-comparison') {
      const timeDim = dimensions?.find(d => d.is_time_dimension);
      if (timeDim) addToZone(timeDim.id, timeDim.display_name, 'columns');
      templateMeasures.forEach((m, i) => { if (i < 2) addToZone(m.id, m.display_name, 'values'); });
    } else if (template.id === 'variance') {
      const catDim = dimensions?.find(d => !d.is_time_dimension);
      if (catDim) addToZone(catDim.id, catDim.display_name, 'rows');
      templateMeasures.forEach((m, i) => { if (i < 2) addToZone(m.id, m.display_name, 'values'); });
    } else {
      templateMeasures.forEach((m, i) => { if (i < 3) addToZone(m.id, m.display_name, 'values'); });
    }
    setTemplatesOpen(false);
  }, [dimensions, templateMeasures, addToZone, clearZones]);

  // Every native CUBE insert passes here. Excel evaluates the formula through
  // the workbook's one "Tessallite" connection, whatever is selected in the
  // pane, so the insert goes ahead only when the workbook records that
  // connection for the scope selected now (utils/nativeConnection.ts).
  const nativeConnectionReady = useCallback((): boolean => {
    const check = checkNativeConnection(readNativeConnection(), nativeTarget);
    if (check.kind === 'matches') return true;
    if (check.kind === 'not_recorded') {
      showToast(strings.toasts.nativeConnectionNotRecorded, 'warning');
      setConnWizardOpen(true);
    } else {
      showToast(templates.toasts.nativeConnectionOtherScope(check.recorded.endpoint, check.recorded.catalog), 'error');
    }
    return false;
  }, [nativeTarget, showToast]);

  const handleInsertFormula = useCallback((formula: string, targetCell: string) => {
    if (!nativeConnectionReady()) return;
    // Bug-7397 R12-1: insertFormula now reports whether the write ACTUALLY
    // happened. A declined overwrite confirm, or blocks held by another Excel
    // operation, must not produce a "Formula inserted" success toast (a busy
    // outcome already raises its own notice; a decline is deliberately silent
    // per the Bug-6709 no-toast-on-decline invariant).
    insertFormula(formula, targetCell, () => isCurrent() && nativeConnectionReady()).then((written) => {
      if (written) showToast(templates.toasts.cubeValueFormulaInsertedNeedsConnection(TESSALLITE_CONNECTION_NAME), 'warning');
    }).catch(() => {
      showToast(strings.toasts.formulaInsertionFailed, 'error');
    });
  }, [insertFormula, showToast, nativeConnectionReady, isCurrent]);

  const handleInsertNamedSetAsFormulas = useCallback(async (ns: NamedSet, memberCount: number, dimension?: string) => {
    if (!isCurrent() || !nativeConnectionReady()) return;
    try {
      const result = await insertNamedSetAsFormulas(
        { ...ns, dimension, personaId, scope, stillCurrent: () => isCurrent() && nativeConnectionReady() },
        TESSALLITE_CONNECTION_NAME,
        memberCount,
      );
      if (result) {
        // Bug-6709: CUBESET formulas need the workbook connection exactly
        // like CUBEVALUE -- warn with the requirement, never bare success.
        showToast(templates.toasts.cubeSetFormulasInsertedNeedsConnection(TESSALLITE_CONNECTION_NAME), 'warning');
        reportNamedSetUsage(projectId, modelId, ns.id, {
          cell_reference: result, usage_type: 'excel_insert',
        }, personaId || undefined, scope).catch(() => {});
      }
    } catch {
      showToast(strings.toasts.formulaInsertionFailed, 'error');
    }
  }, [insertNamedSetAsFormulas, showToast, projectId, modelId, personaId, scope, isCurrent, nativeConnectionReady]);

  // Literal inserts use the same governed evaluation and refusal for every layout.
  const evaluateKpiForInsert = useCallback(async (
    kpi: Kpi, properties: readonly ('value' | 'goal')[], goalLiteral?: number | null,
  ) => {
    const results = await evaluateKpiBatch(projectId, modelId, [kpi.id], personaId || undefined, scope);
    if (!isCurrent()) return;
    const evaluation = results.find(result => result.kpi_id === kpi.id);
    const failure = kpiWorksheetFailure(evaluation, properties, goalLiteral);
    if (failure) {
      showToast(templates.toasts.kpiEvaluationFailed(kpi.display_name || kpi.name, failure), 'error');
      return;
    }
    return evaluation;
  }, [projectId, modelId, personaId, scope, isCurrent, showToast]);

  const handleInsertKpiAsFormulas = useCallback(async (kpi: Kpi) => {
    if (!isCurrent()) return;
    const goalLiteral = (kpi.goal_measure_id == null && kpi.target_type === 'static')
      ? kpi.target_value : null;
    // Bug-6728: composite-expression KPIs cannot resolve CUBE formulas.
    // Evaluate via the plugin protocol and insert a literal value+goal block.
    const eligibility = planKpiCubeEligibility(kpi, measures?.map(m => m.id), measures?.map(m => m.name));
    if (eligibility === 'composite_expression') {
      try {
        const ev = await evaluateKpiForInsert(kpi, ['value', 'goal'], goalLiteral);
        if (!ev || !isCurrent()) return;
        // Reuse the value+goal insert path with evaluated literal values.
        const result = await insertKpiFormulas(
          { id: kpi.id, name: kpi.name, display_name: kpi.display_name, updated_at: kpi.updated_at },
          null, // no value measure
          null, // no goal measure
          TESSALLITE_CONNECTION_NAME,
          ev.goal ?? goalLiteral,
          ev.value,
          true,  // forceLiteral: never fall through to a permanently-#N/A formula
        );
        if (result) {
          showToast(templates.toasts.compositeKpiFormulaInserted(kpi.display_name || kpi.name), 'info');
        }
      } catch {
        showToast(strings.toasts.formulaInsertionFailed, 'error');
      }
      return;
    }
    if (!nativeConnectionReady()) return;
    const valueMeasure = kpi.native_metadata?.value_governed
      ? undefined : measures?.find(m => m.id === kpi.value_measure_id);
    const goalMeasure = measures?.find(m => m.id === kpi.goal_measure_id);
    try {
      const result = await insertKpiFormulas(
        { id: kpi.id, name: kpi.name, display_name: kpi.display_name, updated_at: kpi.updated_at },
        valueMeasure?.name || null,
        goalMeasure?.name || null,
        TESSALLITE_CONNECTION_NAME,
        goalLiteral,
      );
      if (result) {
        // Bug-6709: never bare success on a CUBE-formula insert.
        showToast(templates.toasts.kpiFormulasInsertedNeedsConnection(TESSALLITE_CONNECTION_NAME), 'warning');
        // Bug-6728: post-insert undeployed warning (never pre-insert, per
        // the Bug-6709 invariant: no toast for a declined/cancelled insert).
        if (eligibility === 'undeployed') {
          showToast(templates.toasts.undeployedKpiFormulaWarning(kpi.display_name || kpi.name, TESSALLITE_CONNECTION_NAME), 'warning');
        }
        reportKpiUsage(projectId, modelId, kpi.id, {
          cell_reference: result, usage_type: 'excel_insert',
        }, personaId || undefined, scope).catch(() => {});
      }
    } catch {
      showToast(strings.toasts.formulaInsertionFailed, 'error');
    }
  }, [insertKpiFormulas, measures, showToast, projectId, modelId, personaId, scope, isCurrent, evaluateKpiForInsert, nativeConnectionReady]);

  // Phase A: insert a measure as a TESSALLITE.VALUE() custom function formula
  // (connectionless -- the default action on the sigma icon).
  // Task 3: respects the global insert-mode setting. In 'static' mode, fetches
  // the current value via plugin-execute and writes it as a literal cell value.
  const handleInsertMeasureAsFunction = useCallback(async (measureId: string) => {
    if (!isCurrent()) return;
    const m = measures?.find(fm => fm.id === measureId);
    if (!m) return;
    const modelSlug = modelsList?.find(ml => ml.id === modelId)?.slug || modelsList?.find(ml => ml.id === modelId)?.name || '';
    if (!modelSlug) {
      showToast(strings.toasts.insertFailed, 'error');
      return;
    }

    const mode = await getInsertMode();
    if (!isCurrent()) return;
    if (mode === 'static') {
      // Bug-7393: fetch the value and write via values channel (insertLiteral),
      // NOT the formula channel. Source-derived strings starting with '='
      // would otherwise execute as formulas (CWE-1236).
      try {
        const params: PluginExecuteParams = { projectId, modelId, personaId: personaId || undefined, ...scope };
        const result = await executeQuery({ measures: [m.name], limit: 1 }, params);
        if (!isCurrent()) return;
        // BA-01: a row-security deny-all returns HTTP 200 with a COUNT-shaped
        // 0. Writing it would state "zero" where the truth is "not permitted";
        // explain the denial and leave the target cell untouched.
        const plan = planStaticMeasureInsert(result, m.name);
        if (plan.kind === 'denied') {
          showToast(strings.toasts.queryRowSecurityDenied, 'warning');
          return;
        }
        if (plan.kind === 'empty') {
          showToast(strings.toasts.noMeasureValue, 'info');
          return;
        }
        if (await insertLiteral(plan.value)) showToast(strings.toasts.valueInserted, 'success');
      } catch (error) {
        showToast(error instanceof ReportQueryError ? error.message : strings.toasts.insertFailed, 'error');
      }
      return;
    }

    // Default 'live' mode: insert TESSALLITE.VALUE formula.
    const escapedSlug = modelSlug.replace(/"/g, '""');
    const escapedName = m.name.replace(/"/g, '""');
    const formula = `=TESSALLITE.VALUE("${escapedSlug}","${escapedName}")`;
    try {
      if (await insertFormula(formula)) showToast(strings.toasts.formulaInserted, 'success');
    } catch {
      showToast(strings.toasts.formulaInsertionFailed, 'error');
    }
  }, [measures, insertFormula, insertLiteral, showToast, modelsList, modelId, projectId, personaId, scope, isCurrent]);

  // Advanced: insert a measure as a CUBEVALUE formula (requires workbook connection).
  const handleInsertMeasureAsFormula = useCallback(async (measureId: string) => {
    if (!isCurrent()) return;
    const m = measures?.find(fm => fm.id === measureId);
    if (!m || !nativeConnectionReady()) return;
    try {
      const result = await insertMeasureAsFormula(m.name, TESSALLITE_CONNECTION_NAME);
      const toastCall = describeMeasureFormulaInsertResult(result, TESSALLITE_CONNECTION_NAME);
      if (toastCall) showToast(toastCall.message, toastCall.severity);
    } catch {
      showToast(strings.toasts.formulaInsertionFailed, 'error');
    }
  }, [measures, insertMeasureAsFormula, showToast, isCurrent, nativeConnectionReady]);

  // Bug-6709: `routedFromAddKpi` marks the Bug-6701 "Add KPI" reroute. The
  // post-insert toast then explains the reroute as well; it is decided from
  // the insert RESULT (pure `describeKpiFormulaInsertResult`), never
  // announced up front -- the insert can be declined by the busy-guard or
  // cancelled at the overwrite confirm. Bug-6721: the value is the reroute
  // REASON from planKpiZoneAdd (no_measure vs unresolvable_measure), so the
  // toast states the true cause.
  const handleInsertKpi = useCallback(async (
    kpi: Kpi,
    mode: string,
    routedFromAddKpi: KpiFormulaRouteReason | false = false,
  ) => {
    if (!isCurrent()) return;
    const kpiDisplayName = kpi.display_name || kpi.name;
    const property = mode === 'value_only' ? 'value'
      : mode === 'status_only' ? 'status'
      : mode === 'trend_only' ? 'trend' : null;
    const registerInsert = async (address: string) => {
      // Row inserts already track their label cell inside useExcel. The
      // single-cell writer has already released the overwritten cell.
      if (property || mode === 'formula_ref') {
        await trackEntityUsage('kpi', kpi.id, kpiDisplayName, address, undefined, kpi.updated_at, modelId, true);
      }
      reportKpiUsage(projectId, modelId, kpi.id, {
        cell_reference: address, usage_type: 'excel_insert',
      }, personaId || undefined, scope).catch(() => {});
    };
    // Trend is served only by the governed evaluation, never by a CUBE member.
    if (property) {
      const model = modelsList?.find(ml => ml.id === modelId);
      const modelSlug = model?.slug || model?.name;
      try {
        const insertMode = await getInsertMode();
        if (!isCurrent()) return;
        if (insertMode === 'static') {
          const ev = await evaluateKpiForInsert(kpi, property === 'value' ? ['value'] : []);
          if (!ev || !isCurrent()) return;
          await insertLiteral(staticKpiCellValue(ev[property], property));
          return;
        }
        if (modelSlug) {
          const kpiNameEscaped = kpi.name.replace(/"/g, '""');
          const slugEscaped = modelSlug.replace(/"/g, '""');
          const address = await insertFormulaWithAddress(`=TESSALLITE.KPI("${slugEscaped}","${kpiNameEscaped}","${property}")`);
          if (address) await registerInsert(address);
          return;
        }
        if (property === 'trend') {
          showToast(strings.toasts.kpiInsertionFailed, 'error');
          return;
        }
      } catch {
        if (isCurrent()) showToast(strings.toasts.kpiInsertionFailed, 'error');
        return;
      }
    }

    const valueMeasure = kpi.native_metadata?.value_governed
      ? undefined : measures?.find(m => m.id === kpi.value_measure_id);
    const goalMeasure = measures?.find(m => m.id === kpi.goal_measure_id);
    // Bug-5294: compute static goal literal for individual KPI insert paths
    const goalLiteral = (kpi.goal_measure_id == null && kpi.target_type === 'static')
      ? kpi.target_value : null;

    try {
      // Bug-6728: check KPI CUBE-formula eligibility. Composite-expression
      // KPIs cannot be served through CUBE formulas at all; for individual
      // inserts, show an explanatory toast and evaluate the literal value.
      const eligibility = planKpiCubeEligibility(kpi, measures?.map(m => m.id), measures?.map(m => m.name));
      if (eligibility === 'composite_expression') {
        // Bug-6728: composite KPIs cannot resolve CUBE formulas on the XMLA
        // surface. Evaluate via the plugin protocol and insert a literal.
        // Respect the user's chosen mode (R3 Finding 5). Gate toast/telemetry
        // on a truthy result (R4 Finding 1: Bug-6709 invariant).
        try {
          const ev = await evaluateKpiForInsert(kpi, mode === 'status_only' ? [] : ['value', 'goal'], goalLiteral);
          if (!ev || !isCurrent()) return;
          let compositeResult: string | null = null;

          if (mode === 'status_only') {
            // Bug-7397 R12 review finding 1 (BLOCKING): this used to insert the
            // CUBE formula and then overwrite the same cell from a raw,
            // UNLOCKED `Excel.run` here in the component -- outside the
            // block-lock contract entirely, and as a second acquisition after
            // the first released. The evaluated status is now handed to
            // insertKpiStatusOnly, which writes it as the cell's only write
            // inside the ONE critical section it already holds.
            compositeResult = await insertKpiStatusOnly(
              kpi.name, TESSALLITE_CONNECTION_NAME, { statusLiteral: ev.status ?? '' },
            );
          } else {
            compositeResult = await insertKpiFormulas(
              { id: kpi.id, name: kpi.name, display_name: kpi.display_name, updated_at: kpi.updated_at },
              null,
              null,
              TESSALLITE_CONNECTION_NAME,
              ev.goal ?? goalLiteral,
              ev.value,
              true,  // forceLiteral: never fall through to a permanently-#N/A formula
            );
          }
          if (compositeResult) {
            showToast(templates.toasts.compositeKpiFormulaInserted(kpiDisplayName), 'info');
            reportKpiUsage(projectId, modelId, kpi.id, {
              cell_reference: compositeResult, usage_type: 'excel_insert',
            }, personaId || undefined, scope).catch(() => {});
          }
        } catch {
          showToast(strings.toasts.formulaInsertionFailed, 'error');
        }
        return;
      }
      // Bug-6714: the pure planner is TOTAL over the published modes for
      // every KPI shape, so no mode can silently fall through -- the old
      // dispatch skipped 'value_only' entirely (`if (valueMeasure)`) for
      // custom/expression KPIs, the exact Bug-6701 silent-no-op class. A
      // measure-less KPI's value comes from its KPI-native CUBEKPIMEMBER
      // Value property (the construct 'formula_ref' already uses).
      const action = planKpiInsertAction(mode, Boolean(valueMeasure));
      if (action === null) {
        // Unknown mode string: a programming error, surfaced -- never silent.
        showToast(strings.toasts.kpiInsertionFailed, 'error');
        return;
      }
      if (!nativeConnectionReady()) return;
      let result: string | null = null;
      switch (action) {
        case 'full_row':
          result = await insertKpiFullRow(
            { id: kpi.id, name: kpi.name, display_name: kpi.display_name, updated_at: kpi.updated_at },
            valueMeasure?.name || null,
            goalMeasure?.name || null,
            TESSALLITE_CONNECTION_NAME,
            goalLiteral,
          );
          break;
        case 'measure_value_cell':
          result = await insertKpiValueOnly(valueMeasure!.name, TESSALLITE_CONNECTION_NAME);
          break;
        case 'kpi_value_formula':
          result = await insertKpiValueFormula(kpi.name, TESSALLITE_CONNECTION_NAME);
          break;
        case 'value_goal_rows':
          result = await insertKpiFormulas(
            { id: kpi.id, name: kpi.name, display_name: kpi.display_name, updated_at: kpi.updated_at },
            valueMeasure?.name || null,
            goalMeasure?.name || null,
            TESSALLITE_CONNECTION_NAME,
            goalLiteral,
          );
          break;
        case 'status_cell':
          result = await insertKpiStatusOnly(kpi.name, TESSALLITE_CONNECTION_NAME);
          break;
      }
      if (result) {
        await registerInsert(result);
        const toastCall = describeKpiFormulaInsertResult(
          result, mode, TESSALLITE_CONNECTION_NAME,
          routedFromAddKpi ? { name: kpiDisplayName, reason: routedFromAddKpi } : null,
        );
        if (toastCall) showToast(toastCall.message, toastCall.severity);
        // Bug-6728: post-insert undeployed warning (never pre-insert).
        if (eligibility === 'undeployed') {
          showToast(templates.toasts.undeployedKpiFormulaWarning(kpiDisplayName, TESSALLITE_CONNECTION_NAME), 'warning');
        }
      }
    } catch {
      showToast(strings.toasts.kpiInsertionFailed, 'error');
    }
  }, [measures, insertKpiFullRow, insertKpiValueOnly, insertKpiFormulas, insertKpiStatusOnly, insertKpiValueFormula, showToast, projectId, modelId, personaId, scope, isCurrent, evaluateKpiForInsert, modelsList, insertLiteral, insertFormulaWithAddress, nativeConnectionReady]);

  // Bug-6701: "Add KPI" (the KpiCard "+" icon / clicking an unchecked row)
  // stages the KPI's value (and goal) measure into the pivot "Values" zone so
  // it can be inserted later as a table/chart/local pivot. That only works
  // for a KPI backed by real measures (`value_measure_id` set) -- every
  // custom/expression KPI (kpi_type "custom" in the model, value_measure_id
  // null) has nothing to stage: buildZoneQuery/SemanticQuery resolve zone
  // items to measure or dimension names only, and the query-router has no
  // field for a KPI expression (sensitive-component guard: fixing that is a
  // query-router change, out of scope here). The previous code silently did
  // nothing for this shape. Route it to the KPI-native insert instead -- the
  // same CUBEKPIMEMBER formula the "Insert options -> Formula Reference" menu
  // already uses successfully for custom KPIs; the post-insert toast (Bug-6709)
  // explains why the action differed from a normal "Add to Values".
  const handleAddKpiToValues = useCallback((kpi: Kpi) => {
    // Bug-6719: pass the loaded (persona-scoped) measure ids so a KPI whose
    // value measure is unresolvable here (deleted, or hidden from this
    // persona) routes to the formula insert instead of staging a dangling
    // UUID that the zone query would reject with an uninterpretable 422.
    const plan = planKpiZoneAdd(kpi, measures?.map(m => m.id));
    if (plan.kind === 'zone_stage') {
      for (const id of [plan.valueMeasureId, plan.goalMeasureId]) {
        if (!id) continue;
        const measure = measures?.find(m => m.id === id);
        addToZone(id, measure?.display_name || kpi.display_name || kpi.name, 'values', undefined, kpi.id);
      }
      return;
    }
    // Bug-6709: no pre-insert toast -- the reroute explanation is part of the
    // post-insert result toast inside handleInsertKpi, so nothing is
    // announced when the insert is declined or cancelled. Bug-6721: pass the
    // plan's reason so the toast states the true cause.
    handleInsertKpi(kpi, 'formula_ref', plan.routeReason ?? 'no_measure');
  }, [measures, addToZone, handleInsertKpi]);

  const handleInsertKpiScorecard = useCallback(async () => {
    if (!isCurrent()) return;
    const scorecardKpis = buildScorecardPayload(kpis ?? [], measures ?? []);
    if (scorecardKpis.length === 0) {
      showToast(strings.toasts.noKpisAvailable, 'info');
      return;
    }

    try {
      const mode = await getInsertMode();
      if (!isCurrent()) return;
      const slug = mode === 'static' ? undefined : modelsList?.find(ml => ml.id === modelId)?.slug;
      if (mode !== 'static' && !slug) {
        showToast(strings.toasts.insertFailed, 'error');
        return;
      }
      let payload = scorecardKpis;
      if (!slug) {
        const batchResults = await evaluateKpiBatch(
          projectId, modelId,
          scorecardKpis.map(k => k.id),
          personaId || undefined, scope,
        );
        if (!isCurrent()) return;
        const evaluated = new Map(batchResults.map(result => [result.kpi_id, result]));
        for (const kpi of scorecardKpis) {
          const failure = kpiWorksheetFailure(evaluated.get(kpi.id), undefined, kpi.goalLiteral);
          if (failure) {
            showToast(templates.toasts.scorecardEvaluationFailed(kpi.display_name || kpi.name, failure), 'error');
            return;
          }
        }
        payload = scorecardKpis.map(kpi => {
          const result = evaluated.get(kpi.id)!;
          return {
            ...kpi,
            evaluatedValue: result.value,
            evaluatedGoal: result.goal,
            evaluatedStatus: result.status,
          };
        });
      }
      const result = await insertKpiScorecard(payload, TESSALLITE_CONNECTION_NAME, slug);
      if (result) {
        showToast(templates.toasts.scorecardInserted(scorecardKpis.length), 'success');
        for (const k of scorecardKpis) {
          reportKpiUsage(projectId, modelId, k.id, {
            cell_reference: result, usage_type: 'excel_insert',
          }, personaId || undefined, scope).catch(() => {});
        }
      }
    } catch {
      showToast(strings.toasts.scorecardInsertionFailed, 'error');
    }
  }, [kpis, measures, insertKpiScorecard, showToast, projectId, modelId, personaId, scope, isCurrent, modelsList]);

  // Task 2: Refresh all tracked Tessallite tables on the active sheet.
  const [tableRefreshLoading, setTableRefreshLoading] = useState(false);
  // Bug-7397 R12-5: the per-table skip/warning REASONS the refresh computes.
  // Every honest skip message the R6-R11 redesign produced was unreachable from
  // the UI: the toast said "1 skipped (see details)" and there was no details
  // view behind it, so a user could not learn WHICH table was skipped, WHY, or
  // that simply refreshing again would fix a transient (concurrency / resize)
  // skip. These rows back the details surface rendered next to the button.
  const [refreshDetails, setRefreshDetails] = useState<RefreshDetailRow[]>([]);
  const [refreshGeneration, setRefreshGeneration] = useState(0);
  // BA-08: awaited refresh lifecycle; failures surface with a retry action.
  const handleRefreshValues = useCallback(() => {
    void runRefreshValues(refreshCustomFunctionValues, showToast, refreshValuesInFlight, setRefreshValuesPending);
  }, [showToast]);

  const refreshCurrency = modelsList?.find(model => model.id === modelId)?.display_currency;
  const handleRefreshSheetData = useCallback(async () => {
    if (!isCurrent()) return;
    setTableRefreshLoading(true);
    setRefreshDetails([]);
    setRefreshGeneration(g => g + 1);
    showToast(strings.tableRefresh.refreshing, 'info', SHEET_REFRESH_TOAST);
    try {
      const result = await refreshTables('activeSheet', personaId, {
        personaLabel: personaLabel(personaId), workingScope: scope, isCurrent, currency: refreshCurrency,
        model: modelId ? { projectId, modelId } : null,
      });
      setRefreshDetails(buildRefreshDetailRows(result));
      // Bug-7397 R12-R4-2: a table can now end up ONLY in `warnings` (a rewrite
      // that failed part-way through is neither a clean refresh nor an
      // untouched skip), so every branch below must consider all three counts.
      if (result.refreshed.length === 0 && result.skipped.length === 0 && result.warnings.length === 0) {
        showToast(strings.tableRefresh.noTables, 'info', SHEET_REFRESH_TOAST);
      } else if (result.skipped.length === 0 && result.warnings.length === 0) {
        showToast(templates.tableRefresh.refreshed(result.refreshed.length), 'success', SHEET_REFRESH_TOAST);
      } else if (result.refreshed.length === 0 && result.warnings.length === 0) {
        showToast(templates.tableRefresh.allSkipped(result.skipped.length), 'warning', SHEET_REFRESH_TOAST);
      } else if (result.refreshed.length === 0 && result.skipped.length === 0) {
        // Warnings only: nothing refreshed cleanly, nothing skipped cleanly --
        // "Refreshed 0 tables" would read as a non-event.
        showToast(templates.tableRefresh.warningsOnly(result.warnings.length), 'warning', SHEET_REFRESH_TOAST);
      } else if (result.skipped.length > 0 && result.warnings.length > 0) {
        // Bug-7397 R7-2: report refreshed / skipped / warned as THREE distinct
        // counts. A warned table was refreshed (not skipped); folding warnings
        // into the skipped count would overstate failures and mislabel a
        // success as a failure.
        showToast(
          templates.tableRefresh.refreshedWithSkippedAndWarnings(
            result.refreshed.length, result.skipped.length, result.warnings.length,
          ),
          'warning', SHEET_REFRESH_TOAST,
        );
      } else if (result.skipped.length > 0) {
        showToast(
          templates.tableRefresh.refreshedWithSkipped(result.refreshed.length, result.skipped.length),
          'warning', SHEET_REFRESH_TOAST,
        );
      } else {
        // Refreshed with warnings only (data written, some provenance failed).
        showToast(
          templates.tableRefresh.refreshedWithWarnings(result.refreshed.length, result.warnings.length),
          'warning', SHEET_REFRESH_TOAST,
        );
      }
    } catch {
      showToast(strings.toasts.queryExecutionFailed, 'error', SHEET_REFRESH_TOAST);
    } finally {
      setTableRefreshLoading(false);
    }
  }, [projectId, modelId, personaId, personaLabel, showToast, scope, isCurrent, refreshCurrency]);

  // Task 3: Insert-mode toggle (live vs static).
  const [insertModeState, setInsertModeState] = useState<'live' | 'static'>('live');
  useEffect(() => {
    getInsertMode().then(setInsertModeState).catch(() => {});
  }, []);
  const handleInsertModeChange = useCallback(async (newMode: 'live' | 'static') => {
    const { setInsertMode } = await import('../../utils/storage');
    await setInsertMode(newMode);
    setInsertModeState(newMode);
  }, []);

  // F-025-11 / Bug-6904: add a named set to a zone as a bindable item. We resolve
  // the set's dimension (via the pure resolveNamedSetDimension helper) and its
  // member keys (via the preview endpoint) so the query builder can place the
  // dimension on the axis and constrain it with an `in` filter — instead of
  // sending the set's UUID, which the binder rejects.
  const handleAddNamedSetToZone = useCallback(async (ns: NamedSet, zone: Zone) => {
    if (!isCurrent()) return;
    setPendingAdds(n => n + 1);
    try {
      const preview = await previewNamedSet(projectId, modelId, ns.id, personaId || undefined, scope);
      if (!isCurrent()) return;
      if (preview.warnings?.length) {
        showToast(previewWarnings(preview.warnings).join(' '), 'warning');
        return;
      }
      const dim = resolveNamedSetDimension(ns, preview);
      if (!dim && preview.items.length) {
        showToast(strings.toasts.namedSetAdvancedExpression, 'info');
        return;
      }
      const memberKeys = (preview.items || []).map(i => i.key)
        .filter(key => key !== null);
      if (!dim || preview.items.length === 0) {
        showToast(strings.toasts.namedSetNoMembers, 'info');
        return;
      }
      const gate = evaluateNamedSetZoneGate(ns, preview);
      if (!gate.safe) {
        const nsLabel = ns.display_name || ns.name;
        const message =
          gate.reason === 'truncated_dynamic'
            ? templates.namedSet.dynamicTruncated(nsLabel, memberKeys.length, preview.total_count)
            : gate.reason === 'incomplete_keys'
              ? templates.namedSet.incompleteKeys(nsLabel)
              : templates.namedSet.truncated(nsLabel, preview.total_count, memberKeys.length);
        showToast(message, 'warning');
        return;
      }
      if (memberKeys.length === 0) {
        showToast(strings.toasts.namedSetNoMembers, 'info');
        return;
      }
      addResolvedToZone({
        id: ns.id,
        name: ns.display_name || ns.name,
        zone,
        kind: 'named_set',
        bindDimension: dim,
        ...(gate.dynamic ? { liveSet: true } : { memberKeys }),
      });
    } catch (e) {
      if (isCurrent()) showToast(previewErrorMessage(e), 'error');
    } finally {
      setPendingAdds(n => n - 1);
    }
    // Bug-6364: personaId must be a dependency — the named-set preview resolves
    // membership under the active persona, so a stale closure would bind the set
    // using the PREVIOUS persona's row-security view after a persona switch.
  }, [previewNamedSet, projectId, modelId, personaId, scope, isCurrent, addResolvedToZone, showToast]);

  // F-025-11 / Bug-6738: add a hierarchy (whole or a specific level) to a
  // zone. The hierarchy list endpoint omits level key-attributes, so we fetch
  // detail and resolve the level(s) to bindable dimensions.
  //
  // Bug-6738: when adding a WHOLE hierarchy (level === undefined), add ALL
  // levels as ordered columns (coarse to fine) -- not just the leaf. If some
  // level cannot be resolved, warn explicitly (never-silent contract).
  const handleAddHierarchyToZone = useCallback(async (h: Hierarchy, level: HierarchyLevel | undefined, zone: Zone) => {
    if (!isCurrent()) return;
    setPendingAdds(n => n + 1);
    try {
      const rawDetail = await getHierarchyDetail(projectId, modelId, h.id, personaId || undefined, scope);
      if (!isCurrent()) return;
      // Bug-6738 / R1 Finding 3: sort defensively by level_number ascending
      // so the coarse-to-fine order is guaranteed locally regardless of the
      // backend's response ordering.
      const detail = [...rawDetail].sort((a, b) => a.level_number - b.level_number);

      if (level) {
        // Single level add: resolve the specific level.
        let dimName = level.dimensionName;
        if (!dimName) {
          const target = detail.find(l => l.name === level.name) ?? detail.find(l => l.level_number === level.level_number);
          dimName = target?.dimensionName;
        }
        if (!dimName) {
          showToast(strings.toasts.hierarchyResolveFailed, 'error');
          return;
        }
        const d = dimensions?.find(x => x.name === dimName);
        addResolvedToZone({
          id: `${h.id}:${level.level_number}`,
          name: `${h.display_name || h.name}: ${level.name}`,
          zone,
          kind: 'hierarchy_level',
          bindDimension: dimName,
          data_type: d?.data_type,
        });
      } else {
        // Bug-6738: whole hierarchy add -- add ALL levels coarse to fine.
        // The detail array is ordered by level_number ascending (coarsest
        // first), which is exactly the column order the user expects.
        const unresolvedLevels: string[] = [];
        let addedCount = 0;
        for (const lv of detail) {
          if (!lv.dimensionName) {
            unresolvedLevels.push(lv.name);
            continue;
          }
          const d = dimensions?.find(x => x.name === lv.dimensionName);
          addResolvedToZone({
            id: `${h.id}:${lv.level_number}`,
            name: `${h.display_name || h.name}: ${lv.name}`,
            zone,
            kind: 'hierarchy_level',
            bindDimension: lv.dimensionName,
            data_type: d?.data_type,
          });
          addedCount++;
        }
        if (unresolvedLevels.length > 0 && addedCount > 0) {
          // Some levels resolved, some did not -- warn explicitly.
          showToast(
            templates.toasts.hierarchyPartialLevels(h.display_name || h.name, unresolvedLevels),
            'warning',
          );
        } else if (addedCount === 0) {
          showToast(strings.toasts.hierarchyResolveFailed, 'error');
        }
      }
    } catch {
      showToast(strings.toasts.hierarchyDetailFailed, 'error');
    } finally {
      setPendingAdds(n => n - 1);
    }
  }, [getHierarchyDetail, projectId, modelId, personaId, scope, isCurrent, dimensions, addResolvedToZone, showToast]);

  useEffect(() => {
    if (kpisLoading || namedSetsLoading) return;
    if (!kpis && !namedSets) return;
    const allEntities: { id: string; type: 'named_set' | 'kpi'; certification_status: string; updated_at?: string }[] = [];
    if (namedSets) {
      for (const ns of namedSets) {
        allEntities.push({ id: ns.id, type: 'named_set', certification_status: ns.certification_status, updated_at: ns.updated_at });
      }
    }
    if (kpis) {
      for (const k of kpis) {
        allEntities.push({ id: k.id, type: 'kpi', certification_status: k.certification_status, updated_at: k.updated_at });
      }
    }
    const entityLookup = new Map(allEntities.map(e => [`${e.type}:${e.id}`, e]));
    // F-025-16: scope the staleness comparison to the loaded model so switching
    // models / opening another workbook does not flag healthy entities as
    // "Deleted from server".
    checkStaleEntities(allEntities, modelId).then(stale => {
      const skipKeys = new Set<string>();
      for (const s of stale) {
        const key = `${s.entry.type}:${s.entry.id}`;
        const current = entityLookup.get(key);
        if (s.entry.updatedAt && current?.updated_at && s.entry.updatedAt !== current.updated_at) {
          skipKeys.add(key);
        }
      }
      if (stale.length > 0) {
        setStaleDialogEntries(stale);
        pendingStaleUpdate.current = { entities: allEntities, skipKeys, modelId };
      } else {
        updateManifestStatuses(allEntities, undefined, modelId);
      }
    }).catch(() => {});
  }, [kpis, kpisLoading, namedSets, namedSetsLoading, modelId]);

  const loading = measuresLoading || dimsLoading || hierLoading;

  // F-025-27: sortable fields are the measures + row/column dimensions placed in
  // the zones, keyed by their resolved technical name (what order_by expects)
  // with the friendly label for display.
  const sortOptions = useMemo(() => {
    const seen = new Set<string>();
    const opts: { field: string; label: string }[] = [];
    for (const i of zoneItems) {
      if (i.zone !== 'values' && i.zone !== 'rows' && i.zone !== 'columns') continue;
      const field = resolveZoneItemName(i, { measures, dimensions });
      if (seen.has(field)) continue;
      seen.add(field);
      opts.push({ field, label: i.name });
    }
    return opts;
  }, [zoneItems, measures, dimensions]);

  // Clear a stale sort selection when its field leaves the zones.
  useEffect(() => {
    if (sortField && !sortOptions.some(o => o.field === sortField)) {
      setSortField('');
      setTopN(null);
    }
  }, [sortOptions, sortField]);

  return (
    <Box sx={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <Box data-testid="report-actions" sx={{ flexShrink: 0 }}>
      <ZoneMappingGrid
        items={zoneItems}
        onRemove={removeFromZone}
        onClear={clearZones}
        onInsertTable={handleInsertTable}
        onInsertChart={handleInsertChart}
        onInsertLocalPivot={handleInsertLocalPivot}
        onOpenTemplates={() => setTemplatesOpen(true)}
        onUpdateFilter={updateFilterItem}
        compatibilityWarning={zoneCompatibility.blocking ? {
          title: strings.reportBuilder.incompatibleFields,
          messages: compatibilityMessages,
          compatibleDimensionNames: zoneCompatibility.compatibleDimensionNames,
        } : null}
        insertDisabledReason={compatibilityBlockedReason ?? (pendingAdds > 0 ? strings.reportBuilder.fieldBeingAdded : null)}
        compatibilityForItem={zoneCompatibility.compatibilityForItem}
        onRefreshValues={handleRefreshValues}
        refreshValuesLoading={refreshValuesPending}
        onRefreshSheetData={handleRefreshSheetData}
        refreshSheetDataLoading={tableRefreshLoading}
        onOpenCubeWizard={() => setCubeWizardOpen(true)}
        onOpenConnectionWizard={() => setConnWizardOpen(true)}
        onOpenTrace={lastQuery ? () => setTraceOpen(true) : undefined}
        hasLastQuery={Boolean(lastQuery)}
        insertMode={insertModeState}
        onInsertModeChange={handleInsertModeChange}
      />
      {topN && (
        <Chip
          label={templates.reportBuilder.topNLimit(topN.limit)}
          size="small"
          onDelete={() => setTopN(null)}
          sx={{ mx: 1.25, my: 0.5 }}
        />
      )}

      </Box>
      <RefreshDetailsPanel key={refreshGeneration} rows={refreshDetails} />

      {/* Keep library sections in normal block flow: MUI Collapse must not be a flex item. */}
      <Box data-testid="field-library-scroll" sx={{ flex: 1, minHeight: 0, overflowY: 'auto', overflowX: 'hidden' }}>

      <Box sx={{ px: 1.25, py: 0.5, display: 'flex', alignItems: 'center', gap: 0.75, borderBottom: `1px solid ${tokens.colorBorderLight}`, bgcolor: tokens.colorWhite }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <SearchBar
            value={search}
            onChange={setSearch}
            placeholder={strings.reportBuilder.searchFields}
          />
        </Box>
        <Tooltip title={strings.reportBuilder.certifiedHint}>
          <Box component="label" sx={{ display: 'flex', alignItems: 'center', gap: 0.25, flexShrink: 0, cursor: 'pointer' }}>
            <input
              type="checkbox"
              checked={certifiedOnly}
              onChange={(event) => setCertifiedOnly(event.target.checked)}
              aria-label={strings.reportBuilder.certifiedOnly}
              style={{ width: 13, height: 13, margin: 0, accentColor: tokens.colorPrimary }}
            />
            <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary }}>{strings.reportBuilder.certified}</Typography>
          </Box>
        </Tooltip>
        <Tooltip title={strings.reportBuilder.sortBy}>
          <span>
            <IconButton
              size="small"
              aria-label={strings.reportBuilder.sortBy}
              onClick={(event) => setSortAnchorEl(event.currentTarget)}
              disabled={sortOptions.length === 0}
              sx={{ width: 24, height: 24, color: sortField ? tokens.colorPrimary : tokens.colorTextSecondary, '&:hover': { bgcolor: tokens.colorPrimaryBg }, '&.Mui-disabled': { color: '#b0b0b0' } }}
            >
              <SortOutlined sx={{ fontSize: 16 }} />
            </IconButton>
          </span>
        </Tooltip>
        <Popover
          open={Boolean(sortAnchorEl)}
          anchorEl={sortAnchorEl}
          onClose={() => setSortAnchorEl(null)}
          anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
          transformOrigin={{ vertical: 'top', horizontal: 'right' }}
        >
          <Box sx={{ p: 1.25, width: 220 }}>
            <Typography sx={{ fontSize: 10, fontWeight: 700, color: tokens.colorTextSecondary, textTransform: 'uppercase', letterSpacing: '0.04em', mb: 0.5 }}>
              {strings.reportBuilder.sortBy}
            </Typography>
            <Select
              fullWidth
              size="small"
              displayEmpty
              inputProps={{ 'aria-label': strings.reportBuilder.sortBy }}
              value={sortField}
              onChange={(event) => {
                const field = event.target.value;
                if (field !== sortField) setTopN(null);
                setSortField(field);
              }}
              sx={{ fontSize: 11, mb: 0.75, '& .MuiSelect-select': { py: 0.5, px: 1 } }}
            >
              <MenuItem value="" sx={{ fontSize: 11 }}>{strings.reportBuilder.sortNone}</MenuItem>
              {sortOptions.map((o) => (
                <MenuItem key={o.field} value={o.field} sx={{ fontSize: 11 }}>{o.label}</MenuItem>
              ))}
            </Select>
            <Select
              fullWidth
              size="small"
              inputProps={{ 'aria-label': strings.reportBuilder.sortDirection }}
              value={sortDir}
              disabled={!sortField}
              onChange={(event) => {
                const direction = event.target.value as 'asc' | 'desc';
                if (direction !== 'desc') setTopN(null);
                setSortDir(direction);
              }}
              sx={{ fontSize: 11, '& .MuiSelect-select': { py: 0.5, px: 1 } }}
            >
              <MenuItem value="asc" sx={{ fontSize: 11 }}>{strings.reportBuilder.sortAscending}</MenuItem>
              <MenuItem value="desc" sx={{ fontSize: 11 }}>{strings.reportBuilder.sortDescending}</MenuItem>
            </Select>
          </Box>
        </Popover>
      </Box>

      <Box sx={{ borderTop: `2px solid ${tokens.colorPrimary}` }}>
      {loading ? (
        <Box sx={{ flex: 1, p: 1.5 }}>
          <Skeleton variant="text" width="60%" height={20} sx={{ mb: 1 }} />
          <Skeleton variant="rectangular" height={48} sx={{ mb: 0.5, borderRadius: 1 }} />
          <Skeleton variant="rectangular" height={48} sx={{ mb: 0.5, borderRadius: 1 }} />
          <Skeleton variant="rectangular" height={48} sx={{ mb: 2, borderRadius: 1 }} />
          <Skeleton variant="text" width="50%" height={20} sx={{ mb: 1 }} />
          <Skeleton variant="rectangular" height={64} sx={{ mb: 0.5, borderRadius: 1 }} />
          <Skeleton variant="rectangular" height={64} sx={{ mb: 0.5, borderRadius: 1 }} />
        </Box>
      ) : (
        <>
          <MeasureLibrary
            measures={filteredMeasures}
            catalog={measures || []}
            searchQuery={debouncedSearch}
            selectedMeasureIds={selectedMeasureIds}
            onToggleMeasure={(measureId) => {
              if (zoneItems.some(i => i.id === measureId && i.zone === 'values')) {
                removeFromZone(measureId, 'values');
              }
            }}
            onAddToValues={(measureId) => {
              const m = (measures || []).find(fm => fm.id === measureId);
              if (m) addToZone(m.id, m.display_name, 'values');
            }}
            onAddToFilter={(measureId) => {
              const m = (measures || []).find(fm => fm.id === measureId);
              if (m) addToZone(m.id, m.display_name, 'filters', 'numeric');
            }}
            onInsertMeasureAsFunction={handleInsertMeasureAsFunction}
            onInsertMeasureAsFormula={handleInsertMeasureAsFormula}
            expanded={measuresExpanded}
            onToggleExpanded={() => setMeasuresExpanded(!measuresExpanded)}
            loading={measuresLoading}
            glossaryEntries={glossary}
          />

          <KpiLibrary
            kpis={filteredKpis}
            measures={measures || []}
            projectId={projectId}
            modelId={modelId}
            personaId={personaId} scope={scope}
            searchQuery={debouncedSearch}
            selectedKpiIds={[...new Set(zoneItems.flatMap(item => item.kpiIds ?? []))]}
            onToggleKpi={kpi => setZoneItems(items => planKpiZoneRemove(items, [kpi.id]))}
            onAddKpiToValues={handleAddKpiToValues}
            onInsertKpiAsFormulas={handleInsertKpiAsFormulas}
            onInsertKpi={handleInsertKpi}
            onInsertScorecard={handleInsertKpiScorecard}
            expanded={kpisExpanded}
            onToggleExpanded={() => setKpisExpanded(!kpisExpanded)}
            loading={kpisLoading}
          />

          <NamedSetLibrary
            dimensions={dimensions}
            namedSets={filteredNamedSets}
            searchQuery={debouncedSearch}
            projectId={projectId}
            modelId={modelId}
            personaId={personaId || undefined} scope={scope}
            onAddToRows={(ns: NamedSet) => { handleAddNamedSetToZone(ns, 'rows'); }}
            onAddToColumns={(ns: NamedSet) => { handleAddNamedSetToZone(ns, 'columns'); }}
            onAddToFilter={(ns: NamedSet) => { handleAddNamedSetToZone(ns, 'filters'); }}
            onInsertAsFormulas={handleInsertNamedSetAsFormulas}
            expanded={namedSetsExpanded}
            onToggleExpanded={() => setNamedSetsExpanded(!namedSetsExpanded)}
            loading={namedSetsLoading}
          />

          <DimensionLibrary
            dimensions={filteredDimensions}
            searchQuery={debouncedSearch}
            onAddToRows={(dimId) => {
              const d = filteredDimensions.find(fd => fd.id === dimId);
              if (d) addToZone(d.id, d.display_name, 'rows');
            }}
            onAddToColumns={(dimId) => {
              const d = filteredDimensions.find(fd => fd.id === dimId);
              if (d) addToZone(d.id, d.display_name, 'columns');
            }}
            onAddToFilter={(dimId) => {
              const d = filteredDimensions.find(fd => fd.id === dimId);
              if (d) addToZone(d.id, d.display_name, 'filters', d.data_type);
            }}
            onPreviewMembers={handlePreviewMembers}
            expanded={dimsExpanded}
            onToggleExpanded={() => setDimsExpanded(!dimsExpanded)}
            loading={dimsLoading}
            memberPreviewDimId={memberPreviewDimId}
            memberPreview={memberPreview}
            membersPreviewLoading={membersPreviewLoading}
            onCloseMemberPreview={closeMemberPreview}
            compatibilityByDimensionId={zoneCompatibility.unavailableByDimensionId}
          />

          <HierarchyLibrary
            hierarchies={hierarchies || []}
            expanded={hierExpanded}
            onToggle={() => setHierExpanded(!hierExpanded)}
            onAssignToRows={(h, level) => { handleAddHierarchyToZone(h, level, 'rows'); }}
          />
        </>
      )}
      </Box>
      </Box>

      <TemplatePicker
        open={templatesOpen}
        onClose={() => setTemplatesOpen(false)}
        onSelect={handleTemplateSelect}
        measureCount={templateMeasures.length}
        hasTimeDimension={dimensions?.some(d => d.is_time_dimension) || false}
        hasCategoricalDimension={dimensions?.some(d => !d.is_time_dimension && isTextualType(d.data_type)) || false}
      />

      <CubeFormulaWizard
        open={cubeWizardOpen}
        onClose={() => setCubeWizardOpen(false)}
        measures={measures || []}
        dimensions={dimensions || []}
        projectId={projectId}
        modelId={modelId}
        personaId={personaId || undefined} scope={scope}
        connectionName={TESSALLITE_CONNECTION_NAME}
        onInsertFormula={handleInsertFormula}
      />

      <LiveConnectionWizard
        open={connWizardOpen}
        onClose={() => setConnWizardOpen(false)}
        serverUrl={serverUrl}
        catalog={xmlaCatalog}
        scope={paneConnection.scope}
      />

      <TraceModal
        open={traceOpen}
        onClose={() => setTraceOpen(false)}
        query={lastQuery}
        route={lastRoute}
        modelName={traceModelName}
        personaName={tracePersonaName}
      />

      <Dialog
        open={staleDialogEntries.length > 0}
        onClose={() => setStaleDialogEntries([])}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <WarningAmberIcon color="warning" />
          {strings.reportBuilder.staleDialogTitle}
        </DialogTitle>
        <DialogContent>
          <Typography variant="body2" color="text.secondary" mb={2}>
            {strings.reportBuilder.staleDialogDescription}
          </Typography>
          <List dense>
            {staleDialogEntries.map(s => (
              <ListItem key={`${s.entry.type}:${s.entry.id}`}>
                <ListItemIcon sx={{ minWidth: 32 }}>
                  <WarningAmberIcon fontSize="small" color={s.reason === 'deprecated' || s.reason === 'deleted' ? 'error' : 'warning'} />
                </ListItemIcon>
                <ListItemText
                  primary={s.entry.displayName}
                  secondary={`${s.entry.type === 'kpi' ? strings.reportBuilder.staleKpi : strings.reportBuilder.staleNamedSet} — ${
                    s.reason === 'deleted' ? strings.reportBuilder.staleDeleted :
                    s.reason === 'deprecated' ? strings.reportBuilder.staleDeprecated :
                    s.reason === 'status_changed' ? templates.reportBuilder.staleStatusChanged(s.currentStatus) :
                    strings.reportBuilder.staleDefinitionUpdated
                  }${s.entry.cellLocations.length > 0 ? ` — ${strings.reportBuilder.staleCells} ${s.entry.cellLocations.join(', ')}` : ''}`}
                  primaryTypographyProps={{ fontSize: 13, fontWeight: 600 }}
                  secondaryTypographyProps={{ fontSize: 11 }}
                />
              </ListItem>
            ))}
          </List>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setStaleDialogEntries([])} size="small">
            {strings.reportBuilder.staleLater}
          </Button>
          <Button
            onClick={() => {
              if (pendingStaleUpdate.current) {
                updateManifestStatuses(
                  pendingStaleUpdate.current.entities,
                  pendingStaleUpdate.current.skipKeys.size > 0 ? pendingStaleUpdate.current.skipKeys : undefined,
                  pendingStaleUpdate.current.modelId,
                );
                pendingStaleUpdate.current = null;
              }
              setStaleDialogEntries([]);
            }}
            size="small"
            variant="contained"
            color="primary"
          >
            {strings.reportBuilder.staleAcceptCurrent}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
