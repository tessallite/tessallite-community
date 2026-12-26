import type { ResultMeta } from '@tessallite/shared-ui';
import type { WorksheetValue } from './dataTypes';
import { distinctMemberCells, pivotMemberCell, type PivotMemberLabels } from './pivotMembers';

import type { ComposedDimensionIdentity, DimensionAnnotationField, Measure } from '../types/tessallite';

export interface ResultAnnotationField {
  title: string;
  type: string;
  format?: string | null;
  /** Excel number format of a custom pattern; presets are mapped from `format`. */
  worksheet_format?: string;
  /**
   * Bug-10302: the field's entity UUID when the producer knows it (an agent
   * turn's citations carry it). Preferred over name/display-name lookups.
   */
  id?: string;
}

export interface ResultAnnotation {
  measures?: Record<string, ResultAnnotationField>;
  dimensions?: Record<string, DimensionAnnotationField>;
  timeDimensions?: Record<string, DimensionAnnotationField>;
}

export interface TableDrillMetadata {
  formatTokens: Record<string, string>;
  numberFormats: Record<string, string>;
  measureColumns: Record<string, string>;
  dimensionColumns: Record<string, string>;
  dimensionIdentities: Record<string, string>;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export function dimensionIdentityToken(identity: ComposedDimensionIdentity): string {
  return JSON.stringify([identity.id, identity.grain_rank]);
}

export interface DrillResultColumn {
  key: string;
  role?: 'dimension' | 'measure';
}

interface ExecutionFilter {
  dimension: string;
  operator: string;
  value?: unknown;
  values?: unknown[];
}

// Keep the persona with its predicates in one chunked workbook entry. In
// particular, a lost persona entry must never turn an assigned user into base.
export function worksheetDrillScope(source?: {
  deployed_version_id?: string | null;
  persona_id?: string | null;
  fact_group_id?: string | null;
  drill_filters?: ExecutionFilter[] | null;
  filters?: ExecutionFilter[];
}) {
  const persona = source?.persona_id;
  const filters = source?.drill_filters === undefined ? source?.filters : source.drill_filters;
  const drillExecution = (persona === null || (typeof persona === 'string' && persona.trim()))
    && Array.isArray(filters)
    ? { persona, filters } : undefined;
  return {
    drillExecution,
    deployedVersionId: source?.deployed_version_id || undefined,
    factGroupId: source?.fact_group_id || undefined,
    personaId: source?.persona_id || undefined,
  };
}

// Only the insertion/refresh boundary knows the actual worksheet headers.
// An explicit empty map proves the result was ungrouped.
export function drillPopulation(
  execution: ReturnType<typeof worksheetDrillScope>['drillExecution'],
  dimensionColumns: Record<string, string>,
) {
  return execution && JSON.stringify({ ...execution, dimensionColumns });
}

export function restoreDrillPopulation(raw: string | undefined, personaId?: string) {
  if (!raw) return undefined;
  try {
    const { persona, filters, dimensionColumns } = JSON.parse(raw);
    if (!dimensionColumns || typeof dimensionColumns !== 'object' || Array.isArray(dimensionColumns)
        || Object.values(dimensionColumns).some(key => typeof key !== 'string' || !key.trim())) return undefined;
    if (persona !== (personaId ?? null) || !Array.isArray(filters)) return undefined;
    const result: import('./cellContext').DrillFilter[] = [];
    for (const { dimension: column, operator, values = [], value } of filters as ExecutionFilter[]) {
      if (typeof column !== 'string' || !column.trim() || !Array.isArray(values)
          || (values.length && value != null)) return undefined;
      const scalar = (v: unknown) => typeof v === 'string' || typeof v === 'boolean'
        || (typeof v === 'number' && Number.isFinite(v) && (!Number.isInteger(v) || Number.isSafeInteger(v)));
      const operands = values.length ? values : Array.isArray(value) ? value : [value];
      switch (operator) {
        case 'is_null': case 'is_not_null':
          if (values.length || value != null) return undefined;
          result.push({ column, op: operator, value: null });
          break;
        case 'in': case 'between':
          if (!operands.length || !operands.every(scalar)
              || (operator === 'between' && operands.length !== 2)) return undefined;
          result.push({ column, op: operator, value: operands });
          break;
        case 'eq': case 'neq': case 'gt': case 'gte': case 'lt': case 'lte': case 'like':
          if (operands.length !== 1 || !scalar(operands[0])) return undefined;
          result.push({ column, op: operator, value: operands[0] });
          break;
        default:
          return undefined;
      }
    }
    return { filters: result, dimensionColumns: dimensionColumns as Record<string, string> };
  } catch {
    return undefined;
  }
}

export interface DrillCoordinates {
  columns: readonly DrillResultColumn[];
  rows: readonly Record<string, unknown>[];
}

export function hasOwnField(fields: object | undefined, key: string): boolean {
  return fields != null && Object.prototype.hasOwnProperty.call(fields, key);
}

export function resultDrillColumns(
  keys: readonly string[],
  annotation: ResultAnnotation | undefined,
  roles?: ResultMeta['column_roles'],
): DrillResultColumn[] {
  return keys.map(key => {
    if (roles) return { key, role: hasOwnField(roles, key) ? roles[key] : undefined };
    const measure = hasOwnField(annotation?.measures, key);
    const dimension = hasOwnField(annotation?.dimensions, key)
      || hasOwnField(annotation?.timeDimensions, key);
    if (measure === dimension) return { key };
    return { key, role: measure ? 'measure' : 'dimension' };
  });
}

export function buildTableDrillMetadata(
  annotation: ResultAnnotation | undefined,
  columns: readonly DrillResultColumn[],
  headers: readonly string[],
  measures: Measure[] = [],
): TableDrillMetadata {
  const formatTokens: Record<string, string> = Object.create(null);
  const numberFormats: Record<string, string> = Object.create(null);
  const measureColumns: Record<string, string> = Object.create(null);
  const dimensionColumns: Record<string, string> = Object.create(null);
  const dimensionIdentities: Record<string, string> = Object.create(null);
  const byName = new Map(measures.map(m => [m.name, m.id]));
  const byId = new Set(measures.map(m => m.id));
  const unambiguous = columns.length === headers.length
    && new Set(headers.map(header => header.toLowerCase())).size === headers.length
    && columns.every(column => column.role);
  for (const [index, { key, role }] of columns.entries()) {
    const header = headers[index];
    // A calculated column has a format but no role, because it is no model field.
    const field = role === 'measure' || (!role && !hasOwnField(annotation?.dimensions, key))
      ? annotation?.measures?.[key] : undefined;
    if (field?.format) formatTokens[header] = field.format;
    if (field?.worksheet_format) numberFormats[header] = field.worksheet_format;
    if (role === 'measure') {
      if (!field) continue;
      const measureId = resolveMeasureId(key, field, byName, byId);
      if (unambiguous && measureId) measureColumns[header] = measureId;
    } else if (unambiguous && role === 'dimension') {
      dimensionColumns[header] = key;
      const dimension = annotation?.dimensions?.[key] ?? annotation?.timeDimensions?.[key];
      if (dimension?.identity) dimensionIdentities[key] = dimensionIdentityToken(dimension.identity);
    }
  }
  return { formatTokens, numberFormats, measureColumns, dimensionColumns, dimensionIdentities };
}

function resolveMeasureId(
  key: string,
  field: ResultAnnotationField,
  byName: Map<string, string>,
  byId: Set<string>,
): string | undefined {
  // An id supplied by the producer is authoritative; it names the measure the
  // result was actually built from.
  if (field.id && UUID_RE.test(field.id)) return field.id;
  if (byId.has(key) || UUID_RE.test(key)) return key;
  return byName.get(key);
}

/** Reuse the workbook's labels on refresh so sorting and reopening preserve row identity. */
export function parseDrillMemberLabels(raw: string): Required<PivotMemberLabels> {
  const labels: unknown = JSON.parse(raw);
  if (!labels || typeof labels !== 'object'
      || !('nullLabel' in labels) || !('emptyLabel' in labels)) {
    throw new Error('Invalid worksheet drill member labels');
  }
  const { nullLabel, emptyLabel } = labels;
  if (typeof nullLabel !== 'string' || typeof emptyLabel !== 'string'
      || !nullLabel || !emptyLabel
      || nullLabel.toLowerCase() === emptyLabel.toLowerCase()
      || nullLabel.startsWith('\\') || emptyLabel.startsWith('\\')) {
    throw new Error('Invalid worksheet drill member labels');
  }
  return { nullLabel, emptyLabel };
}

/** PivotTable source rows: one distinct cell per dimension member, from the original values. */
export function encodePivotDataRows(
  rows: WorksheetValue[][],
  coordinates: DrillCoordinates,
  labels: Required<PivotMemberLabels>,
): WorksheetValue[][] {
  const valueOf = (key: string, record: Record<string, unknown>) =>
    hasOwnField(record, key) ? record[key] : undefined;
  const memberCells = coordinates.columns.map(column => column.role === 'dimension'
    ? distinctMemberCells(coordinates.rows.map(record => valueOf(column.key, record)), labels)
    : undefined);
  return rows.map((row, rowIndex) => row.map((cell, columnIndex) => {
    const cells = memberCells[columnIndex];
    return cells ? cells(valueOf(coordinates.columns[columnIndex].key, coordinates.rows[rowIndex])) : cell;
  }));
}

export function encodeDrillWorksheetRows(
  rows: WorksheetValue[][],
  coordinates: DrillCoordinates,
  labels: Required<PivotMemberLabels>,
): WorksheetValue[][] {
  return rows.map((row, rowIndex) => row.map((cell, columnIndex) => {
    const column = coordinates.columns[columnIndex];
    if (column?.role !== 'dimension') return cell;
    const record = coordinates.rows[rowIndex];
    // A missing field cannot be used as a NULL coordinate.
    const value = hasOwnField(record, column.key) ? record[column.key] : undefined;
    return value === undefined ? '' : pivotMemberCell(value, labels);
  }));
}
