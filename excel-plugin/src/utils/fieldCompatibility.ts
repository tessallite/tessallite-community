import type { Dimension, FieldCompatibilityIssue, FieldCompatibilityResponse } from '../types/tessallite';
import type { ZoneItem } from '../components/ReportBuilder/ZoneMappingGrid';
import { isNullOperator, buildZoneFilters, resolveZoneItemName } from './zoneQuery';
import { strings } from '../i18n/strings';

export interface DimensionCompatibilityState {
  disabled: boolean;
  messages: string[];
  compatibleDimensionNames: string[];
}

export interface ZoneCompatibilityIssue extends FieldCompatibilityIssue {
  measureName: string;
  dimensionName: string;
  filterOnly: boolean;
}

export interface ZoneCompatibilityResult {
  selectedMeasureIds: string[];
  filterMeasureIds: string[];
  queryCombinationCompatible: boolean | null;
  selectedDimensionIds: string[];
  blocking: boolean;
  issues: ZoneCompatibilityIssue[];
  compatibleDimensionNames: string[];
  compatibilityForItem: (item: ZoneItem) => DimensionCompatibilityState | undefined;
  unavailableByDimensionId: Record<string, DimensionCompatibilityState>;
}

function compact(ids: Array<string | null | undefined>): string[] {
  return [...new Set(ids.filter((id): id is string => Boolean(id)))].sort();
}

function displayDimensionName(dimension: Dimension | undefined, fallback: string): string {
  return dimension?.display_name || dimension?.name || fallback;
}

function authorizedDimensionNames(dimensions: Dimension[]): Set<string> {
  const names = new Set<string>();
  for (const dimension of dimensions) {
    names.add(dimension.name);
    names.add(dimension.display_name);
  }
  return names;
}

function resolveDimensionId(item: ZoneItem, dimensions: Dimension[]): string | null {
  if (item.zone === 'values') return null;
  const direct = dimensions.find(d => d.id === item.id);
  if (direct) return direct.id;

  if (item.bindDimension) {
    const bound = dimensions.find(d => d.id === item.bindDimension || d.name === item.bindDimension);
    return bound?.id ?? null;
  }

  return null;
}

function isVerifiedIncompatibility(issue: FieldCompatibilityIssue): boolean {
  return (
    issue.code !== 'SEMANTIC_COMPATIBILITY_NOT_ANALYZED' &&
    issue.code !== 'AMBIGUOUS_JOIN_PATH' &&
    issue.severity !== 'warning'
  );
}

export function selectedCompatibilityIds(items: ZoneItem[], dimensions: Dimension[]) {
  const lists = { dimensions };
  const filterNames = new Set(buildZoneFilters(items, lists).map(filter => filter.dimension));
  const effectiveItems = items.filter(item => item.zone !== 'filters' ||
    filterNames.has(resolveZoneItemName(item, lists)));
  const measureIds = compact(items.filter(item => item.zone === 'values').map(item => item.id));
  const filterMeasureIds = compact(items.filter(item =>
    item.zone === 'filters' && item.kind !== 'named_set' &&
    Boolean(item.operator && (isNullOperator(item.operator) || item.values?.length)) &&
    resolveDimensionId(item, dimensions) === null && !item.bindDimension,
  ).map(item => item.id));
  return {
    measureIds,
    filterMeasureIds,
    queryMeasureIds: compact([...measureIds, ...filterMeasureIds]),
    dimensionIds: compact(effectiveItems.map(item => resolveDimensionId(item, dimensions))),
  };
}

export function evaluateZoneFieldCompatibility(args: {
  items: ZoneItem[];
  dimensions: Dimension[];
  matrix?: FieldCompatibilityResponse | null;
}): ZoneCompatibilityResult {
  const { measureIds, filterMeasureIds, queryMeasureIds, dimensionIds } =
    selectedCompatibilityIds(args.items, args.dimensions);
  const dimensionById = new Map(args.dimensions.map(d => [d.id, d]));
  const authorizedNames = authorizedDimensionNames(args.dimensions);
  const issues: ZoneCompatibilityIssue[] = [];
  const compatibleDimensionNames = new Set<string>();
  const filterOnlyIds = new Set(filterMeasureIds.filter(id => !measureIds.includes(id)));

  if (args.matrix) {
    for (const measureId of queryMeasureIds) {
      const measureEntry = args.matrix.measures[measureId];
      if (!measureEntry) continue;

      for (const dimensionId of dimensionIds) {
        const issue = measureEntry.incompatible_dimensions?.[dimensionId];
        if (!issue) continue;
        if (!isVerifiedIncompatibility(issue)) continue;
        issues.push({
          ...issue,
          measureName: measureEntry.name || measureId,
          dimensionName: displayDimensionName(dimensionById.get(dimensionId), dimensionId),
          filterOnly: filterOnlyIds.has(measureId),
        });
        for (const name of issue.compatible_dimension_names ?? []) {
          if (!authorizedNames.has(name)) continue;
          if (name) compatibleDimensionNames.add(name);
        }
      }
    }

    for (const name of args.matrix.multi_measure?.common_dimension_names ?? []) {
      if (!authorizedNames.has(name)) continue;
      if (name) compatibleDimensionNames.add(name);
    }
  }

  const unavailableByDimensionId = dimensionCompatibilityById(args.matrix, queryMeasureIds, args.dimensions);
  return {
    selectedMeasureIds: measureIds,
    filterMeasureIds,
    queryCombinationCompatible: args.matrix?.query_combination_compatible ?? null,
    selectedDimensionIds: dimensionIds,
    blocking: issues.length > 0 || args.matrix?.query_combination_compatible === false,
    issues,
    compatibleDimensionNames: [...compatibleDimensionNames].sort(),
    unavailableByDimensionId,
    compatibilityForItem(item) {
      const id = resolveDimensionId(item, args.dimensions);
      return id ? unavailableByDimensionId[id] : undefined;
    },
  };
}

export function dimensionCompatibilityById(
  matrix: FieldCompatibilityResponse | null | undefined,
  selectedMeasureIds: string[],
  dimensions: Dimension[],
): Record<string, DimensionCompatibilityState> {
  const result: Record<string, DimensionCompatibilityState> = {};
  const measureIds = compact(selectedMeasureIds);
  const authorizedNames = authorizedDimensionNames(dimensions);

  for (const dimension of dimensions) {
    const messages = new Set<string>();
    const compatibleDimensionNames = new Set<string>();

    if (matrix && measureIds.length > 0) {
      for (const measureId of measureIds) {
        const issue = matrix.measures[measureId]?.incompatible_dimensions?.[dimension.id];
        if (!issue) continue;
        if (!isVerifiedIncompatibility(issue)) continue;
        messages.add(issue.message || strings.reportBuilder.incompatibleFields);
        for (const name of issue.compatible_dimension_names ?? []) {
          if (!authorizedNames.has(name)) continue;
          if (name) compatibleDimensionNames.add(name);
        }
      }
    }

    result[dimension.id] = {
      disabled: messages.size > 0,
      messages: [...messages],
      compatibleDimensionNames: [...compatibleDimensionNames].sort(),
    };
  }

  return result;
}

export function formatZoneCompatibilityMessages(result: ZoneCompatibilityResult): string[] {
  const unique = new Set<string>();
  for (const issue of result.issues) {
    const measureLabel = issue.filterOnly
      ? `${issue.measureName} ${strings.reportBuilder.filterOnlyMeasure}`
      : issue.measureName;
    unique.add(`${issue.dimensionName} with ${measureLabel}: ${issue.message}`);
  }
  if (result.queryCombinationCompatible === false) {
    unique.add(strings.reportBuilder.incompatibleFields);
  }
  return [...unique];
}
