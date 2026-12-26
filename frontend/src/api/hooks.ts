import { useShallow } from "zustand/react/shallow";
import { useCanAuthorModel } from "../auth/useCanAuthorModel";
import { isSystemAdmin, isTenantAdmin } from "../auth/currentUser";
import { useCallback, useEffect, useMemo, useRef } from "react";
import { skipToken, useQueries, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { useBuilderStore, workingModelKey, EMPTY_WORKING_SELECTION, type BuilderWorkingSelection } from "../store/builderStore";
import { getSessionExpiry } from "./auth";
import { safeLocalGet } from "../utils/safeLocalStorage";
import type { Hierarchy, HierarchyDetail, HierarchyLevel, FieldSurfaceScope, FieldTargetAvailability } from "./types";
import type { OptimizerRunEntry } from "./types";
import { useT } from "../i18n";
import {
  authApi,
  aggregatesApi,
  aiOptimizerApi,
  aiSchedulerApi,
  connectionsApi,
  conformedDimensionsApi,
  dataTagsApi,
  dimensionsApi,
  factGroupsApi,
  factGroupAssistantApi,
  downstreamAssetsApi,
  fieldCompatibilityApi,
  hierarchiesApi,
  impactAnalysisApi,
  impactScanApi,
  joinsApi,
  kpisApi,
  llmConfigsApi,
  logsApi,
  measuresApi,
  modelTablesApi,
  namedQueriesApi,
  namedSetsApi,
  modelsApi,
  optimizerApiClient,
  parametersApi,
  preferencesApi,
  queryRouterApiClient,
  personasApi,
  pocketsApi,
  rowSecurityApi,
  projectsApi,
  projectSettingsApi,
  sourcesApi,
  tableAttributesApi,
  targetsApi,
  tenantsApi,
  savedQueriesApi,
  userDefinedAttributesApi,
  editionApi,
  type SavedLibraryScope,
} from "./client";

// ---------------------------------------------------------------------------
// Edition / licensing (read-only badge + current/max display)
// ---------------------------------------------------------------------------

const EDITION_STALE_MS = 5 * 60 * 1000;

export function useEdition() {
  return useQuery({
    queryKey: ["edition"],
    queryFn: () => editionApi.getEdition(),
    staleTime: EDITION_STALE_MS,
  });
}

export function useLimits() {
  return useQuery({
    queryKey: ["edition", "limits"],
    queryFn: () => editionApi.getLimits(),
    staleTime: EDITION_STALE_MS,
  });
}

// ---------------------------------------------------------------------------
// Tenant / Project
// ---------------------------------------------------------------------------

export function useTenantMe() {
  return useQuery({
    queryKey: ["tenant", "me"],
    queryFn: () => tenantsApi.me(),
  });
}

export function useProjects() {
  return useQuery({
    queryKey: ["projects"],
    queryFn: () => projectsApi.list(),
  });
}

export function useProject(projectId: string) {
  return useQuery({
    queryKey: ["projects", projectId],
    queryFn: () => projectsApi.get(projectId),
    enabled: !!projectId,
  });
}

// ---------------------------------------------------------------------------
// Connections
// ---------------------------------------------------------------------------

export function useConnections(projectId: string) {
  return useQuery({
    queryKey: ["connections", projectId],
    queryFn: () => connectionsApi.list(projectId),
    enabled: !!projectId,
  });
}

// ---------------------------------------------------------------------------
// Model
// ---------------------------------------------------------------------------

export function useModels(projectId: string) {
  return useQuery({
    queryKey: ["models", projectId],
    queryFn: () => modelsApi.list(projectId),
    enabled: !!projectId,
  });
}

export function useModel(projectId: string, modelId: string, principalKey?: string | null) {
  return useQuery({
    queryKey: ["models", projectId, modelId, ...(principalKey ? [principalKey] : [])],
    queryFn: () => modelsApi.get(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

/** The model service's verdict for reads reserved to modellers. */
export function useModelPolicyAccess(projectId: string, modelId: string) {
  const model = useModel(projectId, modelId);
  if (model.isLoading) return undefined;
  return model.isSuccess && model.data.caller_can_author === true;
}

// ---------------------------------------------------------------------------
// Sources / Targets
// ---------------------------------------------------------------------------

export function useSources(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["sources", projectId, modelId],
    queryFn: ({ signal }) => sourcesApi.list(projectId, modelId, signal),
    enabled: !!projectId && !!modelId,
  });
}

export function useModelTables(
  projectId: string,
  modelId: string,
  sourceId: string,
) {
  return useQuery({
    queryKey: ["modelTables", projectId, modelId, sourceId],
    queryFn: ({ signal }) => modelTablesApi.list(projectId, modelId, sourceId, signal),
    enabled: !!projectId && !!modelId && !!sourceId,
  });
}

export function useTableAttributes(
  projectId: string,
  modelId: string,
  tableId: string,
  scope?: FieldSurfaceScope,
) {
  return useQuery({
    queryKey: ["tableAttributes", projectId, modelId, tableId, scope ?? null],
    queryFn: ({ signal }) => tableAttributesApi.list(projectId, modelId, tableId, scope, signal),
    enabled: !!projectId && !!modelId && !!tableId && (!scope || (!!scope.principalKey && !!scope.deployedVersionId)),
  });
}

/**
 * The model-wide tables-with-attributes batch.
 *
 * Every caller goes through `fetchQuery` on one key, so callers that refetch at
 * the same moment — the model catalogue and every canvas card after a
 * model-wide invalidation or a window refocus — share a single request instead
 * of one per table (Bug-8196).
 */
function fetchModelTablesWithAttributes(
  queryClient: QueryClient,
  projectId: string,
  modelId: string,
) {
  return queryClient.fetchQuery({
    queryKey: ["modelTablesWithAttributes", projectId, modelId],
    queryFn: () => modelTablesApi.listWithAttributes(projectId, modelId),
    staleTime: 0,
  });
}

/**
 * One table's attributes for its canvas card, read from the model-wide batch.
 * Same cache key the batch hydrates, so an open model makes no extra request.
 */
export function useCanvasTableAttributes(projectId: string, modelId: string, tableId: string) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: ["tableAttributes", projectId, modelId, tableId],
    queryFn: async () => {
      const rows = await fetchModelTablesWithAttributes(queryClient, projectId, modelId);
      const row = rows.find((candidate) => candidate.table.id === tableId);
      // A table the batch does not list (it was just added) is read on its own.
      return row ? row.attributes : tableAttributesApi.list(projectId, modelId, tableId);
    },
    staleTime: 20 * 1000,
  });
}

export function useAllModelTables(
  projectId: string,
  modelId: string,
  sourceIds: string[],
) {
  const canRead = useModelPolicyAccess(projectId, modelId) === true;
  const sortedSourceIds = [...sourceIds].sort();
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: ["allModelTables", projectId, modelId, sortedSourceIds, ...(canRead ? [] : ["restricted"])],
    placeholderData: (previous, query) =>
      canRead && sortedSourceIds.length > 0 && query?.queryKey[1] === projectId &&
      query.queryKey[2] === modelId && query.queryKey.length === 4 ? previous : undefined,
    queryFn: canRead ? async () => {
      // Bug-9158: the Builder canvas needs every table's attributes, so the
      // source/table fan-out was an O(number-of-tables) model-open path.  The
      // model-scoped batch response hydrates both the catalogue and each
      // per-table React Query cache in one request.
      const rows = await fetchModelTablesWithAttributes(queryClient, projectId, modelId);
      for (const row of rows) {
        queryClient.setQueryData(
          ["tableAttributes", projectId, modelId, row.table.id],
          row.attributes,
        );
      }
      return rows;
    } : skipToken,
    // Keep the public hook shape stable for existing panels while retaining
    // the raw batch rows in React Query's cache for consumers that need the
    // already-hydrated attributes (notably ModelDetails/ModelTab).
    select: (rows) => rows.map((row) => row.table),
    enabled: !!projectId && !!modelId && sortedSourceIds.length > 0,
  });
}

export function useTargets(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["targets", projectId, modelId],
    queryFn: () => targetsApi.list(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Dimensions / Measures
// ---------------------------------------------------------------------------

export function useHierarchies(projectId: string, modelId: string, scope?: FieldSurfaceScope) {
  return useQuery({
    queryKey: ["hierarchies", projectId, modelId, ...(scope ? [scope] : [])],
    queryFn: () => hierarchiesApi.list(projectId, modelId, scope),
    enabled: (!!projectId && !!modelId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

/**
 * Fetch every hierarchy on the model together with its levels.  The backend
 * list endpoint returns `Hierarchy[]` (metadata only, no levels). The
 * model-scoped batch endpoint returns the complete details and hydrates the
 * per-hierarchy caches used by detail panels.
 *
 * Used by the canvas segmentation (A1) and hierarchy grouping overlay (A3).
 */
export interface HierarchyWithLevels extends Hierarchy {
  levels: HierarchyLevel[];
}

// React Query creates a result object on each render. Preserve the full
// result contract, including errors and refetch state, while its fields agree.
function useStableFields<T extends object>(value: T): T {
  const select = useShallow((fields: T) => fields);
  return select(value);
}

export function useHierarchiesWithLevels(projectId: string, modelId: string, scope?: FieldSurfaceScope & { deployedOnly?: boolean }) {
  const queryClient = useQueryClient();
  const query = useQuery<HierarchyDetail[]>({
    queryKey: ["hierarchiesWithLevels", projectId, modelId, ...(scope ? [scope] : [])],
    queryFn: async ({ signal }) => {
      const rows = await hierarchiesApi.listWithLevels(projectId, modelId, scope);
      // A cleared session must stay empty even if its HTTP response arrives later.
      signal.throwIfAborted();
      for (const row of rows) {
        queryClient.setQueryData(
          ["hierarchyLevels", projectId, modelId, row.id, ...(scope ? [scope] : [])],
          row.levels,
        );
      }
      return rows;
    },
    enabled: (Boolean(projectId && modelId)) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
  const data = useMemo<HierarchyWithLevels[]>(
    () => (query.data ?? []).map((hierarchy) => ({
      ...hierarchy,
      level_count: hierarchy.levels.length,
      level_names: hierarchy.levels.map((level) => level.name),
    })),
    [query.data],
  );
  const result = useStableFields(query);
  return useMemo(() => ({ ...result, data }), [result, data]);
}

export function useHierarchyLevels(
  projectId: string,
  modelId: string,
  hierarchyId: string,
  scope?: FieldSurfaceScope,
) {
  return useQuery({
    queryKey: ["hierarchyLevels", projectId, modelId, hierarchyId, ...(scope ? [scope] : [])],
    queryFn: () => hierarchiesApi.listLevels(projectId, modelId, hierarchyId, scope),
    enabled: (!!projectId && !!modelId && !!hierarchyId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

export function useHierarchy(
  projectId: string,
  modelId: string,
  hierarchyId: string,
  scope?: FieldSurfaceScope,
) {
  return useQuery({
    queryKey: ["hierarchy", projectId, modelId, hierarchyId, ...(scope ? [scope] : [])],
    queryFn: () => hierarchiesApi.get(projectId, modelId, hierarchyId, scope),
    enabled: (!!projectId && !!modelId && !!hierarchyId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

export function useDimensions(projectId: string, modelId: string, scope?: FieldSurfaceScope & {
  deployedOnly?: boolean;
  filterDimensionIds?: readonly string[];
}) {
  return useQuery({
    queryKey: ["dimensions", projectId, modelId, ...(scope ? [scope] : [])],
    queryFn: ({ signal }) => dimensionsApi.list(projectId, modelId, signal, scope),
    enabled: (!!projectId && !!modelId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

export function useFactGroups(projectId: string, modelId: string, principalKey?: string | null) {
  return useQuery({
    queryKey: ["factGroups", projectId, modelId, ...(principalKey ? [principalKey] : [])],
    queryFn: ({ signal }) => factGroupsApi.list(projectId, modelId, signal),
    enabled: !!projectId && !!modelId,
  });
}

export function useFactGroupAssistant(projectId: string, modelId: string, enabled = true) {
  return useQuery({
    queryKey: ["factGroupAssistant", projectId, modelId],
    queryFn: ({ signal }) => factGroupAssistantApi.get(projectId, modelId, signal),
    enabled: enabled && !!projectId && !!modelId,
  });
}

export function useConformedDimensions(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["conformedDimensions", projectId, modelId],
    queryFn: ({ signal }) =>
      conformedDimensionsApi.list(projectId, modelId, signal),
    enabled: !!projectId && !!modelId,
  });
}

export function useMeasures(projectId: string, modelId: string, scope?: FieldSurfaceScope & { deployedOnly?: boolean }) {
  return useQuery({
    queryKey: ["measures", projectId, modelId, ...(scope ? [scope] : [])],
    queryFn: ({ signal }) => measuresApi.list(projectId, modelId, signal, scope),
    enabled: (!!projectId && !!modelId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

export function useFieldCompatibility(
  projectId: string,
  modelId: string,
  personaId?: string | null,
  measureIds: string[] = [],
  dimensionIds: string[] = [],
  scope?: Omit<FieldSurfaceScope, "personaId">,
  contextDimensionIds: string[] = [],
  filterDimensionIds: string[] = [],
) {
  const sortedMeasureIds = [...new Set(measureIds)].sort();
  const sortedDimensionIds = [...new Set(dimensionIds)].sort();
  const sortedContextIds = [...new Set(contextDimensionIds)].sort();
  const sortedFilterIds = [...new Set(filterDimensionIds)].sort();
  return useQuery({
    queryKey: [
      "fieldCompatibility",
      projectId,
      modelId,
      personaId ?? null,
      sortedMeasureIds,
      sortedDimensionIds,
      sortedContextIds,
      sortedFilterIds,
      scope ?? null,
    ],
    queryFn: ({ signal }) =>
      fieldCompatibilityApi.get(projectId, modelId, {
        ...scope,
        personaId,
        measureIds: sortedMeasureIds,
        dimensionIds: sortedDimensionIds,
        contextDimensionIds: sortedContextIds,
        filterDimensionIds: sortedFilterIds,
        signal,
      }),
    enabled: !!projectId && !!modelId && sortedMeasureIds.length > 0 && (!scope || (!!scope.principalKey && !!scope.deployedVersionId)),
  });
}

export function useFieldSurface(
  projectId: string,
  modelId: string,
  scope: FieldSurfaceScope & {
    deployedVersionId: string | null; principalKey: string | null; includeCompositeOperands?: boolean;
  },
  enabled = true,
) {
  return useQuery({
    queryKey: ["fieldSurface", projectId, modelId, scope],
    queryFn: ({ signal }) => fieldCompatibilityApi.surface(projectId, modelId, scope, signal),
    enabled: enabled && !!projectId && !!modelId && !!scope.deployedVersionId && !!scope.principalKey,
    // No placeholder/previous surface: a new scope must wait for its own verdict.
  });
}

/** Display/target guards consume the existing binding owner's verdict only. */
export function useTargetAvailability(projectId: string, modelId: string,
  options?: { query?: boolean; foreignModelIds?: readonly string[] }) {
  const t = useT();
  const working = useBuilderWorkingScope(projectId, modelId, options?.foreignModelIds ?? [], options?.query ?? false);
  const scoped = !!(working.personaId || working.factGroupId ||
    Object.keys(working.modelPersonas).length || Object.keys(working.modelFactGroups).length);
  const inspection = useFieldSurface(projectId, modelId, {
    ...working.scope,
    deployedVersionId: working.scope.deployedVersionId ?? null,
    principalKey: working.scope.principalKey ?? null,
  }, scoped && working.ready && !options?.query);
  // The ordinary governed catalogue does not enumerate unavailable author targets.
  const queryCatalogue = useQuery({
    queryKey: ["queryFieldSurface", projectId, modelId, working.scope],
    queryFn: ({ signal }) => fieldCompatibilityApi.get(projectId, modelId, { ...working.scope, fieldSurfaceOnly: true, signal }),
    enabled: !!options?.query && scoped && working.ready,
  });
  const surface = useStableFields(options?.query ? queryCatalogue : inspection);
  const data = options?.query ? queryCatalogue.data?.field_surface : inspection.data;
  const ready = !scoped || (working.ready && !surface.isError &&
    data?.model_id === modelId && data.deployed_version_id === working.scope.deployedVersionId &&
    (!working.personaId || data.persona_id === working.personaId) &&
    (!working.factGroupId || data.fact_group_id === working.factGroupId));
  // Fields shared by fact groups are listed under grouping, beside the model's own dimensions.
  const sharedIds = useMemo(() => data?.grouping?.conformed_dimensions?.map(field => field.id) ?? [], [data]);
  const targets = useMemo(() => {
    const entries: FieldTargetAvailability[] = [];
    if (ready && scoped && data) {
      if (options?.query) {
        const fields = { measure: data.measures, dimension: [...data.dimensions ?? [], ...sharedIds],
          hierarchy: data.hierarchies, column: data.columns,
          user_defined_attribute: data.user_defined_attributes } as const;
        for (const [kind, ids] of Object.entries(fields)) for (const id of ids ?? [])
          entries.push({ kind: kind as FieldTargetAvailability["kind"], id, status: "available", reason: null });
      } else entries.push(...data.targets ?? []);
    }
    return new Map(entries.map((target) => [`${target.kind}:${target.id}`, target]));
  }, [ready, scoped, data, sharedIds, options?.query]);
  const filterDimensions = useMemo(() => new Set<string>(
    ready && scoped && data ? [...data.filter_dimensions ?? data.dimensions ?? [], ...sharedIds] : [],
  ), [ready, scoped, data, sharedIds]);
  const snapshot = useMemo(() => ({ scoped, ready, targets, filterDimensions, contextKey: working.contextKey }),
    [scoped, ready, targets, filterDimensions, working.contextKey]);
  const current = useRef(snapshot);
  current.current = snapshot;
  const status = useCallback((kind: FieldTargetAvailability["kind"], id: string | null | undefined) => {
    const value = current.current;
    if (!value.scoped) return "available" as const;
    return value.ready && id ? value.targets.get(`${kind}:${id}`)?.status ?? "unknown" : "unknown";
  }, []);
  const allows = useCallback((kind: FieldTargetAvailability["kind"], id: string | null | undefined, partial = false) => {
    const verdict = status(kind, id);
    return verdict === "available" || (partial && verdict === "partial");
  }, [status]);
  const reason = useCallback((kind: FieldTargetAvailability["kind"], id: string | null | undefined) => {
    if (allows(kind, id)) return "";
    return t(current.current.ready ? "workingTarget.unavailable" : "workingTarget.waiting");
  }, [allows, t]);
  const allowsFilter = useCallback((id: string | null | undefined) => {
    const value = current.current;
    return !value.scoped || !!(value.ready && id && value.filterDimensions.has(id));
  }, []);
  const filterReason = useCallback((id: string | null | undefined) =>
    allowsFilter(id) ? "" : t(current.current.ready ? "workingTarget.unavailable" : "workingTarget.waiting"),
  [allowsFilter, t]);
  const assertAvailable = useCallback((kind: FieldTargetAvailability["kind"], id: string | null | undefined, partial = false) => {
    if (!allows(kind, id, partial)) throw new Error(reason(kind, id));
  }, [allows, reason]);
  const assertCurrent = useCallback((contextKey: string) => {
    if (current.current.contextKey !== contextKey || !current.current.ready)
      throw new Error(t("workingTarget.changed"));
  }, [t]);
  return useMemo(() => ({ ...snapshot, working, surface, status, allows, reason, allowsFilter, filterReason, assertAvailable, assertCurrent }),
    [snapshot, working, surface, status, allows, reason, allowsFilter, filterReason, assertAvailable, assertCurrent]);
}

export function useUserDefinedAttributes(
  projectId: string,
  modelId: string,
  tableId: string,
) {
  return useQuery({
    queryKey: ["userDefinedAttributes", projectId, modelId, tableId],
    queryFn: () => userDefinedAttributesApi.list(projectId, modelId, tableId),
    enabled: !!projectId && !!modelId && !!tableId,
  });
}

// ---------------------------------------------------------------------------
// Joins
// ---------------------------------------------------------------------------

export function useJoins(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["joins", projectId, modelId],
    queryFn: ({ signal }) => joinsApi.list(projectId, modelId, signal),
    enabled: !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Aggregates
// ---------------------------------------------------------------------------

export function useAggregates(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["aggregates", projectId, modelId],
    queryFn: () => aggregatesApi.list(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

// Bug-8113: a pocket is being built while it is ``invalidating``, or while a
// pocket created in the last hour has never completed a refresh. The list is
// re-read until it settles, so the panel shows the pocket become active (or
// failed) without a manual reload.
const POCKET_SETTLING_WINDOW_MS = 60 * 60 * 1000;
const POCKET_SETTLING_FAST_MS = 5_000;
const POCKET_SETTLING_SLOW_MS = 60_000;

export function pocketIsSettling(
  pocket: { status: string; last_refresh_at: string | null; created_at: string; retired_at: string | null },
  now: number = Date.now(),
): boolean {
  if (pocket.retired_at) return false;
  if (pocket.status === "invalidating") return true;
  return (
    !pocket.last_refresh_at
    && pocket.status !== "failed"
    && now - Date.parse(pocket.created_at) < POCKET_SETTLING_WINDOW_MS
  );
}

// Bug-11206: a pocket stuck "invalidating" (the recovery window defaults to
// hours) must not be polled every 5s for as long as the panel is open. Poll
// fast while the list settles, then back off; the key is dropped as soon as
// nothing is settling, so the next create starts fast polling again. The map
// is bounded by the number of open pocket lists (one per model screen).
const _pocketSettlingSince = new Map<string, number>();

export function pocketsSettlingPollMs(
  queryKey: readonly unknown[],
  pockets: Array<{ status: string; last_refresh_at: string | null; created_at: string; retired_at: string | null }>,
  now: number = Date.now(),
): number | false {
  const key = queryKey.join("/");
  if (!pockets.some((pocket) => pocketIsSettling(pocket, now))) {
    _pocketSettlingSince.delete(key);
    return false;
  }
  const since = _pocketSettlingSince.get(key) ?? now;
  _pocketSettlingSince.set(key, since);
  return now - since < POCKET_SETTLING_WINDOW_MS
    ? POCKET_SETTLING_FAST_MS
    : POCKET_SETTLING_SLOW_MS;
}

export function usePockets(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["pockets", projectId, modelId],
    queryFn: () => pocketsApi.list(projectId, modelId),
    enabled: !!projectId && !!modelId,
    refetchInterval: (query) =>
      pocketsSettlingPollMs(query.queryKey, query.state.data ?? []),
  });
}

export function useRowSecurityRules(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["row-security", projectId, modelId],
    queryFn: () => rowSecurityApi.list(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Lineage
// ---------------------------------------------------------------------------

export function useLineage(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["lineage", projectId, modelId],
    queryFn: () => modelsApi.lineage(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Metrics
// ---------------------------------------------------------------------------

export function useMetrics(
  projectId: string,
  modelId: string,
  windowHours = 24,
) {
  return useQuery({
    queryKey: ["metrics", projectId, modelId, windowHours],
    queryFn: () => modelsApi.metrics(projectId, modelId, windowHours),
    enabled: !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Logs
// ---------------------------------------------------------------------------

export function useQueryLogs(
  projectId: string,
  filters: {
    modelId?: string;
    page?: number;
    pageSize?: number;
    status?: string;
    errorType?: string;
    routeType?: string;
    clientKind?: string;
    userIdentity?: string;
    dateFrom?: string;
    dateTo?: string;
    includeProbes?: boolean;
  } = {},
) {
  return useQuery({
    queryKey: ["queryLogs", projectId, filters],
    queryFn: () => logsApi.queries(projectId, filters),
    enabled: !!projectId,
  });
}

export function useMissLogs(projectId: string, modelId?: string) {
  return useQuery({
    queryKey: ["missLogs", projectId, modelId],
    queryFn: () => logsApi.misses(projectId, modelId),
    enabled: !!projectId,
  });
}

export function useModelRefreshRuns(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["modelRefreshRuns", projectId, modelId],
    queryFn: () => aggregatesApi.getModelRuns(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

export function useOptimizerRuns(canAuthor: boolean, modelId: string | undefined) {
  const canRead = canAuthor && isTenantAdmin() && Boolean(modelId);
  const queryClient = useQueryClient();
  // System administrators get all runs; tenant administrators get their own tenant's runs.
  const queryKey = ["optimizerRuns", safeLocalGet("tenant_id", ""), isSystemAdmin(), modelId];
  const runs = useQuery({
    queryKey,
    queryFn: () => optimizerApiClient.getRuns(modelId!),
    enabled: canRead,
    retry: (failureCount, error) => {
      const status = isAxiosError(error) ? error.response?.status : undefined;
      if (status !== 401 && status !== 403) return failureCount < 1;

      // Discard denied history so a subsequent failed refresh cannot redisplay it.
      queryClient.setQueryData<OptimizerRunEntry[]>(queryKey, (cached) =>
        cached?.length ? [] : undefined,
      );
      return false;
    },
    refetchInterval: 30_000,
  });
  return {
    canRead,
    data: canRead ? runs.data : undefined,
    isError: canRead && runs.isError,
    isFetching: canRead && runs.isFetching,
    isLoading: canRead && runs.isLoading,
    refetch: runs.refetch,
  };
}

// ---------------------------------------------------------------------------
// AI Scheduler Config
// ---------------------------------------------------------------------------

export function useAISchedulerConfig(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["aiSchedulerConfig", projectId, modelId],
    queryFn: () => aiSchedulerApi.get(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// LLM Configs
// ---------------------------------------------------------------------------

export function useLLMConfigs(projectId: string | undefined) {
  return useQuery({
    queryKey: ["llmConfigs", projectId],
    queryFn: () => llmConfigsApi.list(projectId as string),
    enabled: Boolean(projectId),
  });
}

// ---------------------------------------------------------------------------
// AI Optimizer Runs
// ---------------------------------------------------------------------------

export function useAIOptimizerRuns(tenantId?: string, modelId?: string, canRead = true) {
  // Bug-6558 — the optimizer route resolves the tenant from the JWT;
  // tenant_id was never a declared query parameter.  We keep the hook
  // signature unchanged (callers still pass tenantId for the query key /
  // enabled guard) but no longer forward it to the API call.
  const resolvedTenantId = tenantId || safeLocalGet("tenant_id", "");
  return useQuery({
    queryKey: ["aiOptimizerRuns", resolvedTenantId, modelId],
    queryFn: () => aiOptimizerApi.listRuns(modelId),
    enabled: !!resolvedTenantId && canRead,
    refetchInterval: 30_000,
  });
}

// F-011-15: the list endpoint returns lightweight summaries (no recommendations,
// raw response, or decision log). Full detail — including those heavy fields —
// is fetched on demand via this hook only when a run row is expanded.
export function useAIOptimizerRun(runId: string | null) {
  return useQuery({
    queryKey: ["aiOptimizerRun", runId],
    queryFn: () => aiOptimizerApi.getRun(runId as string),
    enabled: !!runId,
  });
}

// ---------------------------------------------------------------------------
// Personas (Phase 8.B)
// ---------------------------------------------------------------------------

export function usePersonas(
  projectId: string,
  modelId: string,
  opts?: { forAudience?: boolean; principalKey?: string | null },
) {
  return useQuery({
    queryKey: ["personas", projectId, modelId, opts?.forAudience ?? false, ...(opts?.principalKey ? [opts.principalKey] : [])],
    queryFn: () => personasApi.list(projectId, modelId, opts),
    enabled: !!projectId && !!modelId,
  });
}

/**
 * Builder working choices are UI state only. Metadata validates that a home
 * choice still exists; the router's own-surface binder decides whether a
 * choice may be used. Failed/deleted choices stay selected, never become null:
 * a home choice blocks requests, an operand choice is sent and refused by the
 * binder for the operands that use it. Readiness depends on the home model
 * only; operand metadata never gates the scope.
 */
export function useBuilderWorkingScope(
  projectId: string,
  modelId: string,
  foreignModelIds: readonly string[] = [],
  forAudience = true,
  modelPersonaAuthority?: Readonly<Record<string, string>>,
) {
  const tenant = safeLocalGet("tenant_id", "");
  const sessionRevision = getSessionExpiry();
  const principal = useQuery({
    queryKey: ["me", "builder-working-scope", tenant, sessionRevision],
    queryFn: () => authApi.me(),
    staleTime: 60_000,
    retry: false,
  });
  const principalId = principal.data?.id ? JSON.stringify([tenant, principal.data.id]) : null;
  const principalKey = principalId ? JSON.stringify([principalId, sessionRevision]) : null;
  const ownerPrincipal = useBuilderStore((s) => s.workingPrincipal);
  const setWorkingPrincipal = useBuilderStore((s) => s.setWorkingPrincipal);
  const choices = useBuilderStore((s) => s.workingSelections);
  const setSelection = useBuilderStore((s) => s.setWorkingSelection);
  useEffect(() => {
    if (principalId && !principal.isError) setWorkingPrincipal(principalId);
  }, [principalId, principal.isError, setWorkingPrincipal]);
  const selection = choices[workingModelKey(projectId, modelId)] ?? EMPTY_WORKING_SELECTION;
  const personaId = modelPersonaAuthority === undefined ? selection.personaId : modelPersonaAuthority[modelId] ?? null;
  const model = useStableFields(useModel(projectId, modelId, principalKey));
  const personas = useStableFields(usePersonas(projectId, modelId, { forAudience, principalKey }));
  // The complete authoring list supports explicit preview choices, but its
  // automatic_selection_allowed field is intentionally false for every row.
  // Automatic must use the audience-aware endpoint, which asks the resolver
  // for the caller's actual default/Automatic verdict.
  const audiencePersonas = usePersonas(projectId, modelId, { forAudience: true, principalKey });
  const groups = useStableFields(useFactGroups(projectId, modelId, principalKey));
  const ids = useStableFields([...new Set(foreignModelIds)].sort());
  // Use the existing metadata key so a deployment invalidation of an operand
  // model reaches the operand-scoped field surfaces through principalKey.
  const foreignModels = useQueries({ queries: ids.map((id) => ({
    queryKey: ["models", projectId, id, principalKey],
    enabled: !!principalKey && !!projectId, retry: false,
    queryFn: () => modelsApi.get(projectId, id),
  })) });
  // An explicit operand choice is sent as soon as it is in the store: the
  // router binds it for the operands that use it and refuses only those, and
  // resolves Automatic for every operand model without a choice. Operand
  // metadata only fills the selectors, so it never holds the scope back.
  const operandChoices = { modelPersonas: {} as Record<string, string>, modelFactGroups: {} as Record<string, string> };
  ids.forEach((id) => {
    const choice = choices[workingModelKey(projectId, id)] ?? EMPTY_WORKING_SELECTION;
    const foreignPersonaId = modelPersonaAuthority === undefined ? choice.personaId : modelPersonaAuthority[id] ?? null;
    if (foreignPersonaId) operandChoices.modelPersonas[id] = foreignPersonaId;
    if (choice.factGroupId) operandChoices.modelFactGroups[id] = choice.factGroupId;
  });
  // The store changes on any model's choice; keep these maps while theirs agree.
  const modelPersonas = useStableFields(operandChoices.modelPersonas);
  const modelFactGroups = useStableFields(operandChoices.modelFactGroups);
  // The audience-aware endpoint returns an empty list with 200 when the
  // resolver permits unrestricted Automatic (resolved persona is None); a
  // refusal is represented by returned assigned rows with a false verdict.
  const automaticDecisionReady = !!audiencePersonas.data && !audiencePersonas.isError &&
    (audiencePersonas.data.length === 0 ||
      audiencePersonas.data.some((p) => p.automatic_selection_allowed === true) ||
      // Older model services do not return the verdict. Retain their legacy
      // behavior only when a non-empty response omits it on every row.
      audiencePersonas.data.every((p) => p.automatic_selection_allowed === undefined));
  const principalReady = !!principalKey && !principal.isError && ownerPrincipal === principalId;
  const selectedPersona = principalReady && !personas.isError
    ? personas.data?.find((p) => p.id === personaId)
    : undefined;
  const homePersonaReady = personaId ? !!selectedPersona : automaticDecisionReady;
  const homeMetadataReady = !model.isError && !!personas.data && !personas.isError &&
    !!groups.data && !groups.isError && homePersonaReady &&
    (!selection.factGroupId || groups.data.some((g) => g.id === selection.factGroupId));
  const ready = principalReady &&
    ((!modelId && modelPersonaAuthority !== undefined) ||
      (!!model.data?.deployed_version_id && homeMetadataReady));
  const undeployed = principalReady && homeMetadataReady && model.data?.id === modelId &&
    model.data.deployed_version_id === null;
  const metadataPending = [principal, model, personas, groups].some(query => query.fetchStatus !== "idle");
  const operandVersions = ids.map((id, index) => [id, foreignModels[index].data?.deployed_version_id ?? null]);
  const scope = useStableFields<FieldSurfaceScope>({
    principalKey: principalKey && ids.length ? JSON.stringify([principalKey, operandVersions]) : principalKey, personaId, factGroupId: modelId ? selection.factGroupId : null,
    deployedVersionId: model.data?.deployed_version_id ?? null,
    ...(Object.keys(modelPersonas).length ? { modelPersonas } : {}),
    ...(Object.keys(modelFactGroups).length ? { modelFactGroups } : {}),
  });
  // Request identity: the choices themselves, not operand metadata arriving.
  const contextKey = JSON.stringify([projectId, modelId, { ...scope, principalKey }]);
  const request = useStableFields({
    ...(selection.factGroupId ? { fact_group_id: selection.factGroupId } : {}),
    ...(Object.keys(modelPersonas).length ? { model_personas: modelPersonas } : {}),
    ...(Object.keys(modelFactGroups).length ? { model_fact_groups: modelFactGroups } : {}),
  });
  const loading = !principal.isError && !model.isError && !personas.isError && !groups.isError &&
    (!principal.data || !model.data || !personas.data || !groups.data ||
      (!personaId && !audiencePersonas.data && !audiencePersonas.isError));
  return useMemo(() => ({
    ...selection, personaId, selectedPersona, scope, contextKey, request, ready, homePersonaReady, principalReady, model, personas, groups,
    undeployed, metadataPending,
    loading,
    setPersonaId: (personaId: string | null) => setSelection(projectId, modelId, { personaId }),
    setFactGroupId: (factGroupId: string | null) => setSelection(projectId, modelId, { factGroupId }),
    setModelPersonas: (values: Record<string, string>) => ids.forEach((id) =>
      setSelection(projectId, id, { personaId: values[id] ?? null })),
    setModelFactGroups: (values: Record<string, string>) => ids.forEach((id) =>
      setSelection(projectId, id, { factGroupId: values[id] ?? null })),
    modelPersonas, modelFactGroups,
  }), [selection, personaId, selectedPersona, scope, contextKey, request, ready, homePersonaReady,
    principalReady, model, personas, groups, undeployed, metadataPending, loading, setSelection,
    projectId, modelId, ids, modelPersonas, modelFactGroups]);
}

/**
 * Discover authorized foreign operand models for home-model composites through
 * the governed field-surface owner, even when an operand model's Automatic
 * persona cannot bind yet. The one frontend owner of that discovery: every
 * panel takes the dependency map, the operand catalogue scope and the operand
 * pickers from here and adds only its own query's operand requirements.
 */
export function useCompositeOperandDiscovery(
  projectId: string,
  modelId: string,
  home: Pick<ReturnType<typeof useBuilderWorkingScope>, "scope" | "ready" | "personaId" | "factGroupId">,
  forAudience = true,
) {
  const discovery = useStableFields(useFieldSurface(projectId, modelId, {
    ...home.scope,
    deployedVersionId: home.scope.deployedVersionId ?? null,
    principalKey: home.scope.principalKey ?? null,
    includeCompositeOperands: true,
  }, home.ready));
  const ready = home.ready && !discovery.isError &&
    !!discovery.data && discovery.data.model_id === modelId &&
    discovery.data.deployed_version_id === home.scope.deployedVersionId &&
    (!home.personaId || discovery.data.persona_id === home.personaId) &&
    (!home.factGroupId || discovery.data.fact_group_id === home.factGroupId) &&
    discovery.data.composite_operand_models !== undefined;
  const surface = ready ? discovery.data : undefined;
  const dependencies = surface?.composite_operand_models;
  const homeLower = modelId.toLowerCase();
  const foreignOf = useCallback((operands: readonly string[] | undefined) =>
    (operands ?? []).filter((id) => id && id.toLowerCase() !== homeLower), [homeLower]);
  /** Foreign operand models of the given home measures, sorted. */
  const operandModelIdsOf = useCallback((measureIds: readonly string[]) =>
    [...new Set(measureIds.flatMap((id) => foreignOf(dependencies?.[id])))].sort(), [dependencies, foreignOf]);
  // Callers use these lists as effect and memo dependencies: keep their
  // identity while their members are unchanged.
  const foreignModelIds = useStableFields(operandModelIdsOf(Object.keys(dependencies ?? {})));
  // Every discoverable operand model joins the catalogue scope, so a retained
  // operand choice brings its composite into the governed measure catalogue.
  const catalogue = useBuilderWorkingScope(projectId, modelId, foreignModelIds, forAudience);
  const catalogueScope = useMemo(() => ({
    ...catalogue.scope,
    principalKey: ready ? catalogue.scope.principalKey : null,
    deployedOnly: true,
  }), [catalogue.scope, ready]);
  // Every retained operand choice of the project, read from the selection
  // owner rather than from discovery or a catalogue: neither can say what a
  // submitted query reads, so execution scopes always carry these choices.
  const selections = useBuilderStore((s) => s.workingSelections);
  const retainedModelIds = useStableFields(retainedOperandModelIds(selections, projectId, modelId));
  // Choices the pivot offers beyond its selected measures: a composite's
  // operands while Automatic cannot bind it (it cannot be selected yet), and
  // once any of its operands has a choice, so the choice can change. The SQL
  // and library panels offer every discovered operand model instead.
  const pickerModelIds = useStableFields(operandModelIdsOf(Object.keys(dependencies ?? {}).filter((id) =>
    !surface?.measures.includes(id) || foreignOf(dependencies?.[id]).some((operand) => retainedModelIds.includes(operand)))));
  return useMemo(() => ({
    discovery,
    ready,
    dependencies,
    foreignModelIds,
    operandModelIdsOf,
    catalogue,
    catalogueScope,
    retainedModelIds,
    pickerModelIds,
  }), [discovery, ready, dependencies, foreignModelIds, operandModelIdsOf, catalogue, catalogueScope,
    retainedModelIds, pickerModelIds]);
}

export function useParameters(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["parameters", projectId, modelId],
    queryFn: () => parametersApi.list(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

/**
 * Mandatory read-only preflight for the explicit ``@`` persona contract.
 * It compares persisted persona keys with the deployed parameter snapshot;
 * the editor surfaces any collision without rewriting the saved persona.
 */
export function usePersonaParameterCollisionPreflight(
  projectId: string,
  modelId: string,
  editorAvailable: boolean,
) {
  const enabled = editorAvailable && !!projectId && !!modelId;
  return useQuery({
    queryKey: ["personaParameterCollisionPreflight", projectId, modelId],
    queryFn: enabled ? () => personasApi.parameterCollisionPreflight(projectId, modelId) : skipToken,
  });
}


// ---------------------------------------------------------------------------
// Usage & Downstream Assets
// ---------------------------------------------------------------------------

export function useDownstreamAssets(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["downstream-assets", projectId, modelId],
    queryFn: () => downstreamAssetsApi.list(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

export function useDownstreamAssetSummary(
  projectId: string,
  modelId: string
) {
  return useQuery({
    queryKey: ["downstream-assets-summary", projectId, modelId],
    queryFn: () => downstreamAssetsApi.summary(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

export function useDataTags(projectId: string, modelId: string) {
  const canRead = useModelPolicyAccess(projectId, modelId);
  return useQuery({
    queryKey: ["data-tags", projectId, modelId, ...(canRead ? [] : ["restricted"])],
    queryFn: canRead ? () => dataTagsApi.list(projectId, modelId) : skipToken,
  });
}

export function useGatewayQueryReferences(
  projectId: string,
  modelId: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: ["gateway-query-refs", projectId, modelId],
    queryFn: () => impactScanApi.queryReferences(projectId, modelId),
    enabled: enabled && !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Impact Analysis (Bug-7787, Phase 4)
// ---------------------------------------------------------------------------

export function useImpactCatalogue(
  projectId: string,
  modelId: string,
  params?: { object_types?: string; search?: string; cursor?: string; limit?: number },
) {
  return useQuery({
    queryKey: ["impact-catalogue", projectId, modelId, params],
    queryFn: () => impactAnalysisApi.catalogue(projectId, modelId, params),
    enabled: !!projectId && !!modelId,
  });
}

export function useImpactQuery(
  projectId: string,
  modelId: string,
  body: import("./types_domains/model_impact").ImpactQueryRequest | null,
) {
  return useQuery({
    queryKey: ["impact-query", projectId, modelId, body],
    queryFn: () => impactAnalysisApi.query(projectId, modelId, body!),
    enabled: !!projectId && !!modelId && body !== null,
  });
}

export function useColumnUsage(projectId: string, modelId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["column-usage", projectId, modelId, isTenantAdmin()],
    queryFn: () => impactAnalysisApi.columnUsage(projectId, modelId),
    enabled: enabled && !!projectId && !!modelId,
  });
}

// ---------------------------------------------------------------------------
// Named Sets
// ---------------------------------------------------------------------------

export function useNamedSets(projectId: string, modelId: string, deployedOnly = false, scope?: FieldSurfaceScope) {
  return useQuery({
    // Bug-9091: deployedOnly is part of the key so the builder (live) and a
    // deployed-only consumer never alias the same cache entry, mirroring
    // useKpis's identical deploy-serving-authority contract.
    queryKey: ["namedSets", projectId, modelId, deployedOnly, ...(scope ? [scope] : [])],
    queryFn: () => namedSetsApi.list(projectId, modelId, deployedOnly, scope),
    enabled: (!!projectId && !!modelId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

// ---------------------------------------------------------------------------
// Named Queries
// ---------------------------------------------------------------------------

export const deployedNamedObjectsKey = (projectId: string | undefined, modelId: string | undefined) =>
  ["deployedNamedObjects", projectId, modelId] as const;

export async function invalidateDeployedNamedObjects(
  queryClient: QueryClient,
  projectId: string,
  modelId: string,
) {
  const catalogue = { queryKey: deployedNamedObjectsKey(projectId, modelId) };
  // Discard any in-flight read that could still include the deleted object.
  await queryClient.cancelQueries(catalogue);
  await queryClient.invalidateQueries(catalogue);
}

export function useDeployedNamedObjects(
  projectId: string | undefined,
  modelId: string | undefined,
  scope: FieldSurfaceScope,
  ready: boolean,
) {
  return useQuery({
    queryKey: [...deployedNamedObjectsKey(projectId, modelId), scope],
    queryFn: () => queryRouterApiClient.namedObjects(modelId!, scope),
    enabled: Boolean(modelId) && ready,
  });
}

/** Module-level empty list so an unloaded query never hands consumers a new
 *  array identity every render (Bug-100 ref-stability class). */
const EMPTY_NAMED_QUERIES: import("./types").NamedQuery[] = [];

/**
 * Keep the empty list and wrapper stable across renders. TanStack Query
 * returns a new result object every render, so
 * consumers keying their own useMemo on `data` (the panel's kind filter, the
 * editor's health lookup) would churn otherwise.
 */
export function useNamedQueries(
  projectId: string, modelId: string, viewer?: { scope: FieldSurfaceScope; ready: boolean },
) {
  const enabled = !!projectId && !!modelId && (!viewer || (viewer.ready &&
    !!viewer.scope.principalKey && !!viewer.scope.deployedVersionId));
  const query = useQuery({
    queryKey: ["namedQueries", projectId, modelId, ...(viewer ? [viewer.scope] : [])],
    queryFn: () => namedQueriesApi.list(projectId, modelId, viewer?.scope),
    enabled,
    ...(viewer && { staleTime: 0, gcTime: 0, retry: false }),
  });
  const isLoading = query.isLoading || (!!viewer && (!enabled || query.fetchStatus !== "idle"));
  const isError = query.isError;
  const data = viewer && (isLoading || isError || query.isPlaceholderData)
    ? EMPTY_NAMED_QUERIES : query.data ?? EMPTY_NAMED_QUERIES;
  const isFetching = query.isFetching;
  const refetch = query.refetch;
  return useMemo(
    () => ({ data, isLoading, isError, isFetching, refetch }),
    [data, isLoading, isError, isFetching, refetch],
  );
}

/** Bug-9172: existing QueryLog timing/byte telemetry attributed to one Named
 * Query. The id gate keeps create-mode dialogs from querying an absent row. */
export function useNamedQueryAnalytics(
  projectId: string,
  modelId: string,
  namedQueryId: string | null | undefined,
  days = 30,
) {
  return useQuery({
    queryKey: ["namedQueryAnalytics", projectId, modelId, namedQueryId, days],
    queryFn: () => namedQueriesApi.analytics(projectId, modelId, namedQueryId!, days),
    enabled: Boolean(projectId && modelId && namedQueryId),
  });
}

export interface NamedQueryCaps {
  /** Effective system row cap (named_query.max_rows), null when unavailable. */
  maxRows: number | null;
  /** Effective system column cap (named_query.max_columns), null when unavailable. */
  maxColumns: number | null;
  isLoading: boolean;
  isError: boolean;
}

/** Effective system caps for Named Query authoring, read through the project
 *  settings API (viewer-accessible) so a per-Named-Query null cap can be shown
 *  against the real default instead of a hardcoded literal. Bug-100: the
 *  joined caps AND the wrapper are memoised. */
export function useNamedQueryCaps(projectId: string): NamedQueryCaps {
  const query = useQuery({
    queryKey: ["project-settings", projectId, "named-query-caps"],
    queryFn: () => projectSettingsApi.list(projectId),
    enabled: !!projectId,
  });
  const joined = useMemo(() => {
    const items = query.data ?? [];
    let maxRows: number | null = null;
    let maxColumns: number | null = null;
    for (const item of items) {
      if (item.key === "named_query.max_rows" && typeof item.effective_value === "number") {
        maxRows = item.effective_value;
      } else if (item.key === "named_query.max_columns" && typeof item.effective_value === "number") {
        maxColumns = item.effective_value;
      }
    }
    return { maxRows, maxColumns, isLoading: query.isLoading, isError: query.isError };
  }, [query.data, query.isLoading, query.isError]);
  return joined;
}

// ---------------------------------------------------------------------------
// KPIs
// ---------------------------------------------------------------------------

export function useKpis(
  projectId: string,
  modelId: string,
  personaId?: string | null,
  deployedOnly = false,
  scope?: FieldSurfaceScope,
) {
  return useQuery({
    // F-017-05 / F-103-03 (Bug-9091): consumption surfaces (Model Health
    // scorecard) pass deployedOnly so a certified-but-undeployed edit never
    // reaches the executive card before Deploy. deployedOnly is part of the key
    // so the builder (live) and scorecard (deployed) caches never alias.
    queryKey: ["kpis", projectId, modelId, personaId ?? null, deployedOnly, ...(scope ? [scope] : [])],
    queryFn: () => kpisApi.list(projectId, modelId, personaId ?? undefined, deployedOnly, scope),
    enabled: (!!projectId && !!modelId) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

export function useKpiBatchEvaluation(
  projectId: string,
  modelId: string,
  kpiIds: string[],
  enabled = true,
  personaId?: string | null,
  scope?: FieldSurfaceScope,
) {
  return useQuery({
    // F-017-25: persona_id is part of the key so switching the scorecard's
    // "view as persona" re-evaluates under that persona's measure scope.
    queryKey: ["kpi-batch-eval", projectId, modelId, kpiIds, personaId ?? null, ...(scope ? [scope] : [])],
    queryFn: () =>
      kpisApi.evaluateBatch(
        projectId,
        modelId,
        { kpi_ids: kpiIds },
        personaId ?? undefined,
        scope,
      ),
    enabled: (enabled && !!projectId && !!modelId && kpiIds.length > 0) && (!scope || Boolean(scope.deployedVersionId && scope.principalKey)),
  });
}

// ---------------------------------------------------------------------------
// User preferences (favourites & recently used)
// ---------------------------------------------------------------------------

export function useUserPreferences(projectId: string, modelId: string) {
  return useQuery({
    queryKey: ["preferences", projectId, modelId],
    queryFn: () => preferencesApi.get(projectId, modelId),
    enabled: !!projectId && !!modelId,
  });
}

/**
 * Bug-8183: the calling user's favourited models for one project.
 *
 * Separate query key from ``useUserPreferences`` because it is a different
 * scope, not a different view of the same response — invalidating one must not
 * refetch every open model's preferences.
 */
export function useFavouriteModels(projectId: string) {
  return useQuery({
    queryKey: ["favourite-models", projectId],
    queryFn: () => preferencesApi.getFavouriteModels(projectId),
    enabled: !!projectId,
  });
}

// Source statistics — shared hook for cross-panel stats access (2G)
// ---------------------------------------------------------------------------

import type { ColumnStatistics, SourceStatistics } from "./types";

export function useModelSourceStatistics(
  projectId: string,
  modelId: string,
) {
  const canRead = useCanAuthorModel();
  const sources = useSources(projectId, modelId);
  const sourceIds = useMemo(
    () => (sources.data ?? []).map((s) => s.id),
    [sources.data],
  );

  const statsQueries = useQueries({
    queries: sourceIds.map((sid) => ({
      queryKey: ["source-statistics", sid],
      queryFn: () => optimizerApiClient.getSourceStatistics(sid),
      enabled: !!sid && canRead,
    })),
  });
  const statsData = useStableFields(statsQueries.map((q) =>
    canRead ? q.data as SourceStatistics | undefined : undefined));

  const columnStatsMap = useMemo(() => {
    const map: Record<string, ColumnStatistics> = {};
    for (const data of statsData) {
      if (!data) continue;
      for (const table of data.tables) {
        for (const col of table.columns) {
          map[col.model_column_id] = col;
        }
      }
    }
    return map;
  }, [statsData]);

  const isLoading = sources.isLoading || statsQueries.some((q) => q.isLoading);

  return useMemo(() => ({ columnStatsMap, isLoading }), [columnStatsMap, isLoading]);
}

// ---------------------------------------------------------------------------
// Saved Queries
// ---------------------------------------------------------------------------

type LibraryWorkingContext = Pick<ReturnType<typeof useBuilderWorkingScope>,
  "contextKey" | "personaId" | "factGroupId" | "principalReady" | "loading"> & {
    homePersonaReady?: boolean;
  };

/** Models of the project, other than the home model, holding a retained
 * persona or fact-group choice, sorted. */
export function retainedOperandModelIds(
  selections: Readonly<Record<string, BuilderWorkingSelection>>, projectId: string, modelId: string,
): string[] {
  const ids: string[] = [];
  for (const key of Object.keys(selections)) {
    const [selectionProject, selectionModel] = JSON.parse(key) as [string, string];
    if (selectionProject !== projectId || selectionModel === modelId) continue;
    if (selections[key].personaId || selections[key].factGroupId) ids.push(selectionModel);
  }
  return ids.sort();
}

export function useSavedLibraryScope(projectId: string, modelId: string, working: LibraryWorkingContext) {
  const selections = useBuilderStore((state) => state.workingSelections);
  const choices = { modelPersonas: {} as Record<string, string>, modelFactGroups: {} as Record<string, string> };
  // A library item can refer to a composite absent from the current catalogue.
  for (const id of retainedOperandModelIds(selections, projectId, modelId)) {
    const { personaId, factGroupId } = selections[workingModelKey(projectId, id)];
    if (personaId) choices.modelPersonas[id] = personaId;
    if (factGroupId) choices.modelFactGroups[id] = factGroupId;
  }
  // The store changes on any model's choice; keep these maps while theirs agree.
  const modelPersonas = useStableFields(choices.modelPersonas);
  const modelFactGroups = useStableFields(choices.modelFactGroups);
  const { personaId, factGroupId, contextKey, principalReady, loading, homePersonaReady } = working;
  return useMemo(() => {
    const scope: SavedLibraryScope = { personaId, factGroupId, modelPersonas, modelFactGroups };
    return {
      ...scope, principalReady, loading, homePersonaReady,
      contextKey: JSON.stringify([contextKey, scope]),
    };
  }, [personaId, factGroupId, modelPersonas, modelFactGroups, contextKey, principalReady, loading, homePersonaReady]);
}

export function useSavedQueries(
  projectId: string,
  modelId: string,
  working: ReturnType<typeof useSavedLibraryScope>,
) {
  return useQuery({
    queryKey: ["savedQueries", projectId, modelId, working.contextKey],
    queryFn: ({ signal }) => savedQueriesApi.list(projectId, modelId, working, signal),
    enabled: !!projectId && !!modelId && working.principalReady && !working.loading && working.homePersonaReady !== false,
    staleTime: 0,
    gcTime: 0,
  });
}
