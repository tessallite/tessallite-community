/**
 * Physical-to-semantic data-type classification (M-2 / Bug-1061).
 *
 * The Report Builder needs to know whether a dimension is textual, numeric, a
 * date, or boolean for template selection and worksheet writes. The annotation /
 * dimension `data_type` carries the source's physical type spelling, which
 * differs by source: PostgreSQL says "character varying" / "timestamp
 * without time zone", BigQuery says "STRING" / "INT64", Snowflake says
 * "VARCHAR" / "NUMBER". Comparing `data_type === 'string'` (the canonical
 * semantic word) never matches any of these, so category detection was dead on
 * every real model.
 *
 * This classifier normalises the physical spellings into the four semantic
 * categories the templates reason about. It is client-side DISPLAY/gating
 * logic only — it never builds SQL, so it does no dialect branching for query
 * generation (that stays on the query-router / gateway seams).
 */

import { isNumericType, normalizeTypeToken } from '@tessallite/shared-ui/utils/dataType';
import type { ResultAnnotation } from './drillMetadata';
import { excelDateType, type ExcelDateType } from './excelDates';

export type SemanticTypeCategory = 'text' | 'numeric' | 'date' | 'boolean' | 'unknown';

export interface WorksheetErrorValue {
  readonly kind: 'excel_error';
  readonly code: 'NA';
}

export const EXCEL_NA_ERROR: WorksheetErrorValue = Object.freeze({
  kind: 'excel_error',
  code: 'NA',
});

export function isWorksheetErrorValue(value: unknown): value is WorksheetErrorValue {
  return typeof value === 'object' && value !== null
    && (value as { kind?: unknown }).kind === 'excel_error'
    && (value as { code?: unknown }).code === 'NA';
}

export type WorksheetValue = string | number | boolean;
export type WorksheetCellInput = WorksheetValue | WorksheetErrorValue;
export type WorksheetColumnType = ExcelDateType | 'numeric';

export function worksheetColumnType(type: string | undefined): WorksheetColumnType | undefined {
  return excelDateType(type) ?? (classifyDataType(type) === 'numeric' ? 'numeric' : undefined);
}

export function worksheetColumnTypes(
  keys: string[], annotation?: ResultAnnotation,
): (WorksheetColumnType | undefined)[] {
  return keys.map(key => worksheetColumnType(annotation?.dimensions?.[key]?.type ?? annotation?.timeDimensions?.[key]?.type));
}

export function worksheetDateTypes(columnTypes?: readonly (WorksheetColumnType | undefined)[]): (ExcelDateType | undefined)[] {
  return columnTypes?.map(type => type === 'numeric' ? undefined : type) ?? [];
}

export function toWorksheetValue(value: unknown): WorksheetValue {
  if (value == null) return '';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value;
  return JSON.stringify(value);
}

const INTEGRAL_NUMERIC_TYPE_TOKENS = new Set([
  'INT', 'INTEGER', 'SMALLINT', 'BIGINT', 'TINYINT', 'MEDIUMINT',
  'INT2', 'INT4', 'INT8', 'LONG', 'INT16', 'INT32', 'INT64',
  'UINT', 'UINT16', 'UINT32', 'UINT64',
  'SERIAL', 'SMALLSERIAL', 'BIGSERIAL', 'SERIAL2', 'SERIAL4', 'SERIAL8',
]);

const SCALED_NUMERIC_TYPES = new Set(['NUMERIC', 'DECIMAL', 'NUMBER', 'BIGNUMERIC', 'BIGDECIMAL']);

/**
 * True when the declared source type is a whole-number numeric type. Exact
 * numeric types with a declared scale other than zero, floating-point types
 * and textual identifiers are not integral numeric types.
 */
export function isIntegralNumericType(type: string | null | undefined): boolean {
  if (!type) return false;
  const trimmed = type.trim();
  if (trimmed.endsWith('[]')) return false;
  const token = normalizeTypeToken(trimmed);
  if (INTEGRAL_NUMERIC_TYPE_TOKENS.has(token)) return true;
  if (!SCALED_NUMERIC_TYPES.has(token)) return false;
  const args = trimmed.match(/[A-Za-z0-9_]+\s*\(\s*\d+\s*(?:,\s*(\d+)\s*)?\)/);
  return Boolean(args && (args[1] === undefined || args[1] === '0'));
}

/**
 * Map a physical data-type string to a semantic category.
 * Matching is case-insensitive and accepts qualifiers such as
 * "varchar(255)", "numeric(18,2)" and "timestamp without time zone".
 */
export function classifyDataType(physicalType: string | null | undefined): SemanticTypeCategory {
  if (!physicalType) return 'unknown';
  const t = physicalType.toLowerCase().trim();

  // Boolean — check before numeric ("bit"/"bool" must not fall to numeric).
  if (/\b(bool|boolean|bit)\b/.test(t) || t === 'bool' || t === 'boolean' || t === 'bit') {
    return 'boolean';
  }

  // Date / time — PG "timestamp without time zone", BigQuery DATETIME, etc.
  if (/(date|time|timestamp|datetime)/.test(t)) {
    return 'date';
  }

  // Match the declared scalar type. Enum labels and custom type names may
  // contain words such as "int" or "number" while carrying text identifiers.
  if (isNumericType(t)) {
    return 'numeric';
  }

  // Text — PG character varying/text/char, BigQuery STRING, Snowflake VARCHAR,
  // plus the canonical semantic word "string" and uuid/enum-style categoricals.
  if (/(char|text|string|varchar|clob|uuid|enum|name)/.test(t)) {
    return 'text';
  }

  return 'unknown';
}

/**
 * True when the physical type is a textual/categorical type suitable as a
 * grouping dimension (top-n, categorical, category breakdowns).
 */
export function isTextualType(physicalType: string | null | undefined): boolean {
  return classifyDataType(physicalType) === 'text';
}
