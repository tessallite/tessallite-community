/// <reference types="office-js" />

export interface PivotFieldMapping {
  rowFields: string[];
  columnFields: string[];
  dataFields: string[];
  filterFields: string[];
}

export interface ResolvedPivotFieldMapping {
  rowFields: Excel.PivotHierarchy[];
  columnFields: Excel.PivotHierarchy[];
  dataFields: Excel.PivotHierarchy[];
  filterFields: Excel.PivotHierarchy[];
}

const PIVOT_ZONE_LABELS: Record<keyof PivotFieldMapping, string> = {
  rowFields: 'Rows',
  columnFields: 'Columns',
  dataFields: 'Values',
  filterFields: 'Filters',
};

export class PivotFieldResolutionError extends Error {
  readonly unresolvedByZone: Record<keyof PivotFieldMapping, string[]>;

  constructor(unresolvedByZone: Record<keyof PivotFieldMapping, string[]>) {
    const details = (Object.keys(unresolvedByZone) as Array<keyof PivotFieldMapping>)
      .filter(zone => unresolvedByZone[zone].length > 0)
      .map(zone => `${PIVOT_ZONE_LABELS[zone]}: ${unresolvedByZone[zone].join(', ')}`)
      .join('; ');
    super(`Cannot create local PivotTable because Excel did not expose requested fields. ${details}`);
    this.name = 'PivotFieldResolutionError';
    this.unresolvedByZone = unresolvedByZone;
  }
}

/**
 * Default zone assignment for a local PivotTable built from a result set.
 *
 * The PivotTable's hierarchies are named after the data-sheet HEADERS, which
 * are the technical column names of the result (`base_amount`,
 * `business_date_year`). The annotation is keyed by those same technical
 * names and carries the display title as a value. The mapping therefore uses
 * the annotation KEYS, filtered to the headers actually present, in header
 * order. It used to return the display TITLES ("base amount", "Year (business
 * date ...)"), which never match a hierarchy, so every agent-result pivot
 * failed with "Local PivotTable insertion failed".
 *
 * Without a usable annotation the fallback is positional: first column as the
 * row field, last column as the value field.
 */
export function buildDefaultFieldMapping(
  headers: string[],
  annotation?: {
    measures?: Record<string, { title: string; type: string }>;
    dimensions?: Record<string, { title: string; type: string }>;
  },
): PivotFieldMapping {
  const measureKeys = new Set(Object.keys(annotation?.measures ?? {}));
  const dimensionKeys = new Set(Object.keys(annotation?.dimensions ?? {}));
  const dataFields = headers.filter(h => measureKeys.has(h));
  const rowFields = headers.filter(h => dimensionKeys.has(h));
  if (dataFields.length > 0 || rowFields.length > 0) {
    return {
      rowFields: rowFields.length > 0 ? rowFields : headers.slice(0, 1),
      columnFields: [],
      dataFields,
      filterFields: [],
    };
  }
  return {
    rowFields: headers.length > 1 ? [headers[0]] : [],
    columnFields: [],
    dataFields: headers.length > 1 ? [headers[headers.length - 1]] : [],
    filterFields: [],
  };
}

export function findPivotHierarchy(
  hierarchyMap: Map<string, Excel.PivotHierarchy>,
  field: string,
): Excel.PivotHierarchy | undefined {
  // F-36: Exact match only (case-insensitive, trimmed). Fuzzy includes() removed.
  const exact = hierarchyMap.get(field);
  if (exact) return exact;
  const normalised = field.toLowerCase().trim();
  for (const [name, hier] of hierarchyMap) {
    if (name.toLowerCase().trim() === normalised) return hier;
  }
  return undefined;
}

export function resolvePivotFieldMapping(
  hierarchyMap: Map<string, Excel.PivotHierarchy>,
  fieldMapping: PivotFieldMapping,
): ResolvedPivotFieldMapping {
  const unresolvedByZone: Record<keyof PivotFieldMapping, string[]> = {
    rowFields: [],
    columnFields: [],
    dataFields: [],
    filterFields: [],
  };

  const resolveZone = (zone: keyof PivotFieldMapping): Excel.PivotHierarchy[] => {
    const resolved: Excel.PivotHierarchy[] = [];
    for (const field of fieldMapping[zone]) {
      const hierarchy = findPivotHierarchy(hierarchyMap, field);
      if (hierarchy) {
        resolved.push(hierarchy);
      } else {
        unresolvedByZone[zone].push(field);
      }
    }
    return resolved;
  };

  const resolved = {
    rowFields: resolveZone('rowFields'),
    columnFields: resolveZone('columnFields'),
    dataFields: resolveZone('dataFields'),
    filterFields: resolveZone('filterFields'),
  };

  if ((Object.keys(unresolvedByZone) as Array<keyof PivotFieldMapping>).some(zone => unresolvedByZone[zone].length > 0)) {
    throw new PivotFieldResolutionError(unresolvedByZone);
  }

  return resolved;
}
