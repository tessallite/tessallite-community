/**
 * Query router API.
 * Phase 2: Used by Report Builder to execute, explain, and validate queries.
 * Phase 3: Used for drill-through and member discovery.
 */
import { getNamedSets, previewNamedSet } from './modelService';
import { ReportQueryError, evaluateNamedSetZoneGate, resolveNamedSetDimension } from '../utils/zoneQuery';
import { unsafeMeasureCell } from '../utils/measureValues';
import { CELL_MESSAGES } from '../utils/cellMessages';
import { strings } from '../i18n/strings';
import { apiClient } from './client';
import type {
  FilterOperand, SemanticQuery, ExecuteResponse,
  DiscoverMembersResponse, DrillOption, DrillThroughResponse,
  WorkingScope,
} from '../types/tessallite';

// Bug-10304: the web server sends bare /api/ paths to the model service; the
// query router is reached under /query-router/ (the web app's
// queryRouterBaseUrl does the same). /api/v1/plugin/ is the one router path
// with its own route, so it keeps its bare form.
const QUERY_ROUTER_PREFIX = '/query-router';

export interface PluginExecuteParams extends WorkingScope {
  projectId: string;
  modelId: string;
  personaId?: string;
  includeChartMembers?: boolean;
}

export async function executeQuery(
  query: SemanticQuery,
  params: PluginExecuteParams,
): Promise<ExecuteResponse> {
  // Resolve on every execution, including replay from saved table metadata.
  // Never replace a missing or incomplete list with an unfiltered request.
  const { projectId, modelId, personaId } = params;
  const filters = query.filters?.map(({ dimension, operator, values }) => ({ dimension, operator, values }));
  const dynamic = query.filters?.some(f => f.namedSet);
  if (filters && query.filters && dynamic) {
    if (!params.deployedVersionId) throw new ReportQueryError(strings.provenance.listUnavailable);
    const sets = await getNamedSets(projectId, modelId, personaId, params);
    const memberships = new Map<string, { dimension: string | null; keys: FilterOperand[] }>();
    for (const [index, filter] of query.filters.entries()) {
      if (!filter.namedSet) continue;
      const set = sets.find(s => s.id === filter.namedSet?.id);
      // Only the gateway knows an Advanced MDX list's dimension; the preview below returns it.
      if (!set || filter.operator !== 'in'
          || (set.list_type !== 'advanced_mdx' && resolveNamedSetDimension(set) !== filter.dimension)) {
        throw new ReportQueryError(strings.provenance.listUnavailable);
      }
      let members = memberships.get(set.id);
      if (!members) {
        const preview = await previewNamedSet(projectId, modelId, set.id, personaId, params);
        if (preview.warnings?.length || !preview.items.length || preview.total_count == null
            || !evaluateNamedSetZoneGate(set, preview).safe) {
          throw new ReportQueryError(strings.provenance.listUnavailable);
        }
        members = { dimension: resolveNamedSetDimension(set, preview), keys: preview.items.map(item => item.key!) };
        memberships.set(set.id, members);
      }
      if (members.dimension !== filter.dimension) throw new ReportQueryError(strings.provenance.listUnavailable);
      filters[index].values = members.keys;
    }
  }
  const result = await apiClient.post<ExecuteResponse>('/api/v1/plugin/execute', {
    ...(dynamic ? { expected_deployed_version_id: params.deployedVersionId } : {}),
    project_id: params.projectId,
    model_id: params.modelId,
    measures: query.measures,
    dimensions: query.dimensions,
    filters,
    measure_filters: query.measureFilters?.map(f => ({
      measure_id: f.measureId,
      operator: f.operator,
      values: f.values,
      effective_aggregation: f.effectiveAggregation,
    })),
    limit: query.limit,
    limit_is_user_requested: query.limitIsUserRequested ?? false,
    offset: query.offset,
    // F-025-27: the backend accepts order_by ([{field, direction}]) and offset
    // with injection-hardened validation, but the plugin never sent ordering.
    // Translate the SemanticQuery `order` map into the wire shape so the Report
    // Builder's sort selection reaches the query-router.
    order_by: query.order
      ? Object.entries(query.order).map(([field, direction]) => ({ field, direction }))
      : undefined,
    persona_id: params.personaId,
    ...(params.includeChartMembers ? { include_chart_members: true } : {}),
    ...(params.factGroupId ? { fact_group_id: params.factGroupId } : {}),
    ...(params.modelFactGroups ? { model_fact_groups: params.modelFactGroups } : {}),
    ...(params.modelPersonas ? { model_personas: params.modelPersonas } : {}),
  });
  const measures = Object.keys(result.annotation?.measures ?? {});
  const columns = measures.length ? measures : query.measures ?? [];
  if (result.data?.some((_, index) => columns.some(column => unsafeMeasureCell(result, index, column)))) {
    throw new ReportQueryError(CELL_MESSAGES.precisionLoss);
  }
  return result;
}

// F-025-20 / F-025-21: the dead `explainQuery` client was removed. It posted
// the semantic JSON as `raw_query` to `/api/v1/explain`, which parses SQL — the
// plugin never builds SQL, so the call could only ever fail, and it was
// imported nowhere. Route visibility for the plugin now comes from the
// `route` field on the /plugin/execute response (see PluginRouteTrace), which
// the Query Trace modal renders.

export async function discoverMembers(
  modelId: string,
  dimensionName: string,
  personaId?: string,
  scope?: WorkingScope,
): Promise<DiscoverMembersResponse> {
  return apiClient.post<DiscoverMembersResponse>(`${QUERY_ROUTER_PREFIX}/api/v1/discover/members`, {
    model_id: modelId,
    dimension_name: dimensionName,
    persona_id: personaId,
    ...(scope?.factGroupId ? { fact_group_id: scope.factGroupId } : {}),
    ...(scope?.modelFactGroups ? { model_fact_groups: scope.modelFactGroups } : {}),
    ...(scope?.modelPersonas ? { model_personas: scope.modelPersonas } : {}),
  });
}

export async function getDrillOptions(measureId: string, context: Record<string, unknown>): Promise<DrillOption[]> {
  const resp = await apiClient.post<{ hierarchies: DrillOption[] }>(
    `${QUERY_ROUTER_PREFIX}/api/v1/measures/${measureId}/drill-options`, context,
  );
  return resp.hierarchies ?? [];
}

export async function drillThrough(
  measureId: string,
  context: Record<string, unknown>,
  cursor?: string,
): Promise<DrillThroughResponse> {
  return apiClient.post<DrillThroughResponse>(`${QUERY_ROUTER_PREFIX}/api/v1/measures/${measureId}/drill-through`, {
    ...context,
    cursor,
  });
}
