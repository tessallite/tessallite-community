import { kpiForDisplay } from '../utils/kpiValue';
/**
 * Model service API.
 */
import { apiClient } from './client';
import type {
  Project, Model, Measure, Dimension, Hierarchy, HierarchyLevel, Kpi, KpiEvaluateResponse,
  KpiEvaluateWireResponse, KpiBatchResult, KpiBatchWireResponse,
  NamedSet, NamedSetPreviewResponse,
  Persona, FactGroup, WorkingScope, GlossaryEntry, AliasMapEntry, FieldCompatibilityResponse, MeasurePredicate,
} from '../types/tessallite';

export async function getProjects(signal?: AbortSignal): Promise<Project[]> {
  const raw = await apiClient.get<Record<string, unknown>[]>('/api/v1/projects', {
    signal,
  });
  return raw.map(p => ({
    id: String(p.id),
    name: String(p.display_name ?? p.name ?? p.slug ?? ''),
    slug: String(p.slug ?? ''),
  }));
}

export async function getModels(projectId: string, signal?: AbortSignal): Promise<Model[]> {
  const raw = await apiClient.get<Record<string, unknown>[]>(
    `/api/v1/projects/${projectId}/models`,
    { signal },
  );
  return raw.map(m => ({
    id: String(m.id),
    name: String(m.display_name ?? m.name ?? m.slug ?? ''),
    slug: String(m.slug ?? ''),
    description: m.description != null ? String(m.description) : undefined,
    deployed_version_id: m.deployed_version_id != null ? String(m.deployed_version_id) : undefined,
    deployed: Boolean(m.deployed),
    display_currency: m.display_currency != null ? String(m.display_currency) : undefined,
  }));
}

export async function getModel(projectId: string, modelId: string, personaId?: string): Promise<Model> {
  const m = await apiClient.get<Record<string, unknown>>(`/api/v1/projects/${projectId}/models/${modelId}${consumptionQuery(personaId)}`);
  return {
    id: String(m.id),
    name: String(m.display_name ?? m.name ?? m.slug ?? ''),
    slug: String(m.slug ?? ''),
    description: m.description != null ? String(m.description) : undefined,
    deployed_version_id: m.deployed_version_id != null ? String(m.deployed_version_id) : undefined,
    deployed: Boolean(m.deployed),
    display_currency: m.display_currency != null ? String(m.display_currency) : undefined,
  };
}

/** Query string for an end-user consumption read from the deployed contract. */
function consumptionQuery(personaId?: string, scope?: WorkingScope): string {
  const params = new URLSearchParams({ deployed_only: 'true' });
  if (personaId) params.set('persona_id', personaId);
  if (scope?.factGroupId) params.set('fact_group_id', scope.factGroupId);
  for (const [model, group] of Object.entries(scope?.modelFactGroups ?? {})) params.append('model_fact_group', `${model}:${group}`);
  for (const [model, persona] of Object.entries(scope?.modelPersonas ?? {})) params.append('model_persona', `${model}:${persona}`);
  return `?${params.toString()}`;
}

export async function getMeasures(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<Measure[]> {
  return apiClient.get<Measure[]>(
    `/api/v1/projects/${projectId}/models/${modelId}/measures${consumptionQuery(personaId, scope)}`,
  );
}

export async function getDimensions(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<Dimension[]> {
  return apiClient.get<Dimension[]>(
    `/api/v1/projects/${projectId}/models/${modelId}/dimensions${consumptionQuery(personaId, scope)}`,
  );
}

export async function getHierarchies(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<Hierarchy[]> {
  return apiClient.get<Hierarchy[]>(
    `/api/v1/projects/${projectId}/models/${modelId}/hierarchies${consumptionQuery(personaId, scope)}`,
  );
}

/**
 * Fetch a single hierarchy's full level detail.
 *
 * The list endpoint returns only `level_names`; the detail endpoint returns
 * each level's published dimension name. Report Builder uses that name to
 * bind a level the user adds to their report.
 */
export async function getHierarchyDetail(
  projectId: string, modelId: string, hierarchyId: string, personaId?: string, scope?: WorkingScope,
): Promise<HierarchyLevel[]> {
  const raw = await apiClient.get<{
    levels?: { name: string; ordinal: number; time_unit?: string | null; key_dimension_name?: string | null; key_attribute?: { name?: string } | null }[];
  }>(`/api/v1/projects/${projectId}/models/${modelId}/hierarchies/${hierarchyId}${consumptionQuery(personaId, scope)}`);
  return (raw.levels ?? []).map(lv => ({
    name: lv.name,
    level_number: lv.ordinal,
    time_unit: lv.time_unit ?? undefined,
    dimensionName: lv.key_dimension_name === undefined ? lv.key_attribute?.name : lv.key_dimension_name ?? undefined,
  }));
}

/**
 * Query string for a CONSUMPTION-surface read (Bug-8710).
 *
 * The Excel add-in is an end-user BI transport, not an authoring surface. The
 * deployed model snapshot is the single serving authority for a definition:
 * "the deployed snapshot is the contract; the live state is editor-only"
 * (F-013-01, architecture_model-versioning-and-deploy.md), stated operationally
 * for these routes by F-017-05 — BI catalogue surfaces send `deployed_only`,
 * and only the model builder omits it.
 *
 * Without it the pane advertised definitions nobody had deployed, and the CUBE
 * formula it then inserted was resolved by the GATEWAY, which serves the
 * deployed snapshot — so the draft the pane showed produced a permanent #N/A.
 * A modeller who wants to see drafts uses the model builder.
 */
export async function getKpis(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<Kpi[]> {
  return apiClient.get<Kpi[]>(
    `/api/v1/projects/${projectId}/models/${modelId}/kpis${consumptionQuery(personaId, scope)}`,
  );
}

export async function evaluateKpi(projectId: string, modelId: string, kpiId: string, personaId?: string, scope?: WorkingScope): Promise<KpiEvaluateResponse> {
  // Bug-6361: thread the active persona so the single-KPI evaluation (Report
  // Builder KPI cards) returns the same value the batch path and the rest of the
  // pane show, instead of the default-persona value (cross-surface mismatch).
  // Bug-9881: and deployed_only, because the number the card shows is a served
  // number — it must come from the deployed snapshot, not a live editor draft.
  const result = await apiClient.post<KpiEvaluateWireResponse>(
    `/api/v1/projects/${projectId}/models/${modelId}/kpis/${kpiId}/evaluate${consumptionQuery(personaId, scope)}`,
  );
  return kpiForDisplay(result);
}

/**
 * Evaluate a batch of KPIs.
 *
 * F-025-03: the endpoint requires a `{kpi_ids: [...]}` body (a body-less POST
 * 422s) and returns the canonical `KPIBatchResponse` envelope
 * `{ results: KPIEvaluateResponse[], evaluation_ms }` — not a bare array.
 * The caller passes the loaded KPI ids and receives the unwrapped per-KPI
 * results. `persona_id` is threaded so KPI values match the active persona
 * (consistent with the Report Builder).
 */
export async function evaluateKpiBatch(
  projectId: string,
  modelId: string,
  kpiIds: string[],
  personaId?: string,
  scope?: WorkingScope,
): Promise<KpiBatchResult[]> {
  if (kpiIds.length === 0) return [];
  const resp = await apiClient.post<KpiBatchWireResponse>(
    `/api/v1/projects/${projectId}/models/${modelId}/kpis/evaluate-batch${consumptionQuery(personaId, scope)}`,
    { kpi_ids: kpiIds },
  );
  return (resp.results ?? []).map(kpiForDisplay);
}

function namedSetQuery(personaId?: string, scope?: WorkingScope): string {
  const query = consumptionQuery(personaId, scope);
  return scope?.deployedVersionId
    ? query + '&expected_deployed_version_id=' + encodeURIComponent(scope.deployedVersionId)
    : query;
}

export async function getNamedSets(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<NamedSet[]> {
  return apiClient.get<NamedSet[]>(
    `/api/v1/projects/${projectId}/models/${modelId}/named-sets${namedSetQuery(personaId, scope)}`,
  );
}

/**
 * Bug-8712: preview returns the MEMBERS that are written into worksheet cells,
 * so an unpinned read changes the numbers in someone's spreadsheet the moment a
 * modeller edits an expression — no Deploy required. `deployed_only` on this
 * route means "compute from the deployed definition", not merely "filter": the
 * flag had to be added to the endpoint, because the list route's flag resolves
 * a definition and this route builds its query from the row's own
 * builder_definition/expression.
 */
export async function previewNamedSet(projectId: string, modelId: string, setId: string, personaId?: string, scope?: WorkingScope): Promise<NamedSetPreviewResponse> {
  return apiClient.post<NamedSetPreviewResponse>(
    `/api/v1/projects/${projectId}/models/${modelId}/named-sets/${setId}/preview${namedSetQuery(personaId, scope)}&report_set=true&client_kind=plugin`,
  );
}

export async function getFactGroups(projectId: string, modelId: string, personaId?: string): Promise<FactGroup[]> {
  return apiClient.get<FactGroup[]>(`/api/v1/projects/${projectId}/models/${modelId}/fact-groups${consumptionQuery(personaId)}`);
}

export async function getPersonas(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<Persona[]> {
  return apiClient.get<Persona[]>(`/api/v1/projects/${projectId}/models/${modelId}/personas${consumptionQuery(personaId, scope)}&for_audience=true`);
}

export async function getGlossary(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<GlossaryEntry[]> {
  const params = new URLSearchParams(consumptionQuery(personaId, scope));
  if (scope?.deployedVersionId) params.set('expected_deployed_version_id', scope.deployedVersionId);
  return apiClient.get<GlossaryEntry[]>(`/api/v1/projects/${projectId}/models/${modelId}/glossary?${params}`);
}

export async function getAliasMap(projectId: string, modelId: string, personaId?: string, scope?: WorkingScope): Promise<AliasMapEntry[]> {
  const params = consumptionQuery(personaId, scope);
  const resp = await apiClient.get<{ model_id: string; alias_map: Record<string, string> }>(
    `/api/v1/projects/${projectId}/models/${modelId}/alias-map${params}`,
  );
  const map = resp.alias_map ?? {};
  return Object.entries(map).map(([alias, canonical]) => ({
    alias,
    canonical,
    object_type: 'measure' as const,
  }));
}

export async function getFieldCompatibility(
  projectId: string,
  modelId: string,
  options: {
    personaId?: string | null;
    factGroupId?: string | null;
    modelFactGroups?: Record<string, string>;
    modelPersonas?: Record<string, string>;
    measureIds?: string[];
    dimensionIds?: string[];
    contextDimensionIds?: string[];
    filterDimensionIds?: string[];
    measureFilters?: MeasurePredicate[];
  } = {},
): Promise<FieldCompatibilityResponse> {
  const params = new URLSearchParams({ deployed_only: 'true' });
  if (options.personaId) params.set('persona_id', options.personaId);
  if (options.factGroupId) params.set('fact_group_id', options.factGroupId);
  for (const [model, group] of Object.entries(options.modelFactGroups ?? {})) params.append('model_fact_group', `${model}:${group}`);
  for (const [model, persona] of Object.entries(options.modelPersonas ?? {})) params.append('model_persona', `${model}:${persona}`);
  const ids = (values: string[] = []) => [...new Set(values)].filter(Boolean).sort();
  // The ids go in the body: a web address cannot hold the fields of a large model.
  return apiClient.post<FieldCompatibilityResponse>(
    `/api/v1/projects/${projectId}/models/${modelId}/field-compatibility?${params}`,
    {
      measure_ids: ids(options.measureIds),
      dimension_ids: ids(options.dimensionIds),
      context_dimension_ids: ids(options.contextDimensionIds),
      filter_dimension_ids: ids(options.filterDimensionIds),
      measure_filters: [...(options.measureFilters ?? [])].sort((a, b) =>
        a.measureId.localeCompare(b.measureId) || a.operator.localeCompare(b.operator) ||
        JSON.stringify(a.values).localeCompare(JSON.stringify(b.values))).map(filter => JSON.stringify(filter)),
    },
  );
}

export interface EntityUsageCreate {
  workbook_id?: string;
  worksheet?: string;
  cell_reference?: string;
  usage_type: string;
}

/** Usage is accepted only for a set or KPI the caller's selected persona and scope can see. */
export async function reportNamedSetUsage(
  projectId: string, modelId: string, namedSetId: string, body: EntityUsageCreate,
  personaId?: string, scope?: WorkingScope,
): Promise<void> {
  await apiClient.post(
    `/api/v1/projects/${projectId}/models/${modelId}/named-sets/${namedSetId}/usage${consumptionQuery(personaId, scope)}`,
    body,
  );
}

export async function reportKpiUsage(
  projectId: string, modelId: string, kpiId: string, body: EntityUsageCreate,
  personaId?: string, scope?: WorkingScope,
): Promise<void> {
  await apiClient.post(
    `/api/v1/projects/${projectId}/models/${modelId}/kpis/${kpiId}/usage${consumptionQuery(personaId, scope)}`,
    body,
  );
}
