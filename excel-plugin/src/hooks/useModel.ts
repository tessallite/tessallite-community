/**
 * Model loading hooks.
 * Phase 2: Used by the Report Builder component.
 */
import { useQuery } from '@tanstack/react-query';
import {
  getProjects, getModels, getModel,
  getMeasures, getDimensions, getHierarchies, getKpis, getNamedSets, getPersonas, getGlossary,
  getAliasMap, getFieldCompatibility, getFactGroups,
} from '../api/modelService';

import type { MeasurePredicate, WorkingScope } from '../types/tessallite';

export function useFactGroups(projectId: string | null, modelId: string | null, principalKey?: string | null, personaId?: string | null, version?: string) {
  return useQuery({
    queryKey: ['factGroups', projectId, modelId, principalKey ?? null, personaId ?? null, version],
    queryFn: () => getFactGroups(projectId!, modelId!, personaId || undefined),
    enabled: !!projectId && !!modelId,
    retry: false,
  });
}

export function useProjects() {
  return useQuery({
    queryKey: ['projects'],
    queryFn: ({ signal }) => getProjects(signal),
    enabled: false,
  });
}

export function useModels(projectId: string | null) {
  return useQuery({
    queryKey: ['models', projectId],
    queryFn: ({ signal }) => getModels(projectId!, signal),
    enabled: !!projectId,
  });
}

export function useModel(projectId: string | null, modelId: string | null, scope?: WorkingScope, personaId?: string | null) {
  return useQuery({
    queryKey: ['model', projectId, modelId, scope?.principalKey ?? null, personaId ?? null],
    queryFn: () => getModel(projectId!, modelId!, personaId || undefined),
    enabled: !!projectId && !!modelId,
  });
}

export function useMeasures(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  const versionKey = model?.deployed_version_id || 'latest';
  return useQuery({
    queryKey: ['measures', projectId, modelId, personaId ?? 'base', versionKey, scope ?? null],
    queryFn: () => getMeasures(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
    staleTime: 5 * 60 * 1000,
  });
}

export function useDimensions(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  const versionKey = model?.deployed_version_id || 'latest';
  return useQuery({
    queryKey: ['dimensions', projectId, modelId, personaId ?? 'base', versionKey, scope ?? null],
    queryFn: () => getDimensions(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
    staleTime: 5 * 60 * 1000,
  });
}

export function useHierarchies(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  const versionKey = model?.deployed_version_id || 'latest';
  return useQuery({
    queryKey: ['hierarchies', projectId, modelId, personaId ?? 'base', versionKey, scope ?? null],
    queryFn: () => getHierarchies(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
    staleTime: 5 * 60 * 1000,
  });
}

export function useKpis(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  const versionKey = model?.deployed_version_id || 'latest';
  return useQuery({
    queryKey: ['kpis', projectId, modelId, personaId ?? 'base', versionKey, scope ?? null],
    queryFn: () => getKpis(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
    staleTime: 5 * 60 * 1000,
  });
}

export function useNamedSets(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  const versionKey = model?.deployed_version_id || 'latest';
  return useQuery({
    queryKey: ['namedSets', projectId, modelId, personaId ?? 'base', versionKey, scope ?? null],
    queryFn: () => getNamedSets(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
    staleTime: 5 * 60 * 1000,
  });
}

export function usePersonas(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  return useQuery({
    queryKey: ['personas', projectId, modelId, personaId ?? 'base', model?.deployed_version_id, scope ?? null],
    queryFn: () => getPersonas(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
  });
}

export function useGlossary(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope, ready = true) {
  return useQuery({
    queryKey: ['glossary', projectId, modelId, personaId ?? 'base', scope ?? null],
    queryFn: () => getGlossary(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId && ready,
    staleTime: 5 * 60 * 1000,
  });
}

export function useAliasMap(projectId: string | null, modelId: string | null, personaId?: string | null, scope?: WorkingScope) {
  const { data: model } = useModel(projectId, modelId, scope, personaId);
  return useQuery({
    queryKey: ['aliasMap', projectId, modelId, personaId ?? 'base', model?.deployed_version_id, scope ?? null],
    queryFn: () => getAliasMap(projectId!, modelId!, personaId || undefined, scope),
    enabled: !!projectId && !!modelId,
    staleTime: 5 * 60 * 1000,
  });
}

export function useFieldCompatibility(
  projectId: string | null,
  modelId: string | null,
  personaId?: string | null,
  measureIds: string[] = [],
  dimensionIds: string[] = [],
  scope?: WorkingScope,
  contextDimensionIds: string[] = [],
  filterDimensionIds: string[] = [],
  measureFilters: MeasurePredicate[] = [],
) {
  const sortedValueMeasureIds = [...new Set(measureIds)].sort();
  const sortedDimensionIds = [...new Set(dimensionIds)].sort();
  const sortedContextIds = [...new Set(contextDimensionIds)].sort();
  const sortedFilterIds = [...new Set(filterDimensionIds)].sort();
  const sortedMeasureFilters = [...measureFilters].sort((a, b) =>
    a.measureId.localeCompare(b.measureId) || a.operator.localeCompare(b.operator) ||
    JSON.stringify(a.values).localeCompare(JSON.stringify(b.values)));
  const sortedMeasureIds = [...new Set([
    ...sortedValueMeasureIds,
    ...sortedMeasureFilters.map(filter => filter.measureId),
  ])].sort();
  const filterCacheKey = sortedMeasureFilters.map(filter => JSON.stringify(filter));
  return useQuery({
    queryKey: [
      'fieldCompatibility',
      projectId,
      modelId,
      personaId ?? 'base',
      scope ?? null,
      sortedMeasureIds,
      sortedDimensionIds,
      sortedContextIds,
      sortedFilterIds,
      filterCacheKey,
    ],
    queryFn: () => getFieldCompatibility(projectId!, modelId!, {
      ...scope,
      personaId,
      measureIds: sortedMeasureIds,
      dimensionIds: sortedDimensionIds,
      contextDimensionIds: sortedContextIds,
      filterDimensionIds: sortedFilterIds,
      measureFilters: sortedMeasureFilters,
    }),
    enabled: !!projectId && !!modelId && sortedValueMeasureIds.length > 0,
    staleTime: 60 * 1000,
  });
}
