/**
 * Provenance footer summary builders (Bug-7417).
 *
 * The inserted-table attribution row used to show only model / persona / time.
 * A reader could not tell which filters or ordering produced the numbers, so
 * two tables built from the same measures but different slices looked identical.
 *
 * These pure helpers turn the executed SemanticQuery's `filters` and `order`
 * into short human-readable summaries for the footer. Pure + side-effect-free
 * so the formatting is unit-testable without Office.js.
 */
import { strings } from '../i18n/strings';
import { formatFilterValueList } from './zoneQuery';
import type { QueryFilter as FooterFilter, SemanticQuery } from '../types/tessallite';

export type ProvenanceQuery = Pick<SemanticQuery, 'filters' | 'measureFilters' | 'order' | 'limit' | 'limitIsUserRequested'>;

/** Cap on how many filter values are listed before eliding with an ellipsis. */
const MAX_VALUES_LISTED = 3;

/**
 * Bug-7397 R12-2: the footer occupies exactly ONE row, immediately below the
 * table body. Every producer/consumer of the footer's geometry (the insert
 * path's lock rectangle, the refresh path's locked+rewritten region) derives
 * from this constant so the two can never drift apart.
 */
export const PROVENANCE_FOOTER_ROWS = 1;

/** Separator between the footer's segments (`Source: ... | Model: ... | <date>`). */
const FOOTER_SEGMENT_SEPARATOR = ' | ';

/**
 * Bug-7397 R12-2: the footer's visual styling, shared by the insert path (which
 * applies it) and the refresh path (which re-applies it at the footer's new row
 * and REVERTS it on the row the footer vacated). Both must use the same values
 * or a refreshed footer would drift out of step with a freshly inserted one.
 */
export const FOOTER_FONT_ITALIC = true;
export const FOOTER_FONT_SIZE = 9;
export const FOOTER_FONT_COLOR = '#757575';

/**
 * Render an ISO timestamp as the footer's trailing date segment
 * ("2026-07-28 14:05 UTC"). Single source of truth for both the insert path
 * (useExcel.insertProvenanceFooter) and the refresh path (tableRefresh), so a
 * refreshed footer is formatted identically to the one the insert wrote.
 */
export function formatProvenanceTimestamp(isoTimestamp: string): string {
  return `${isoTimestamp.slice(0, 16).replace('T', ' ')} UTC`;
}

/** Font colour of a footer that marks a partial result. */
export const PARTIAL_FOOTER_FONT_COLOR = '#C62828';

/**
 * Is this cell value a Tessallite provenance footer we wrote?
 *
 * Bug-7397 R12-2: the refresh path only ever MOVES/REWRITES a footer it can
 * positively identify. If the cell below the table holds anything else (the
 * user's own note, a total, or nothing at all), the refresh leaves it alone
 * rather than manufacturing a footer over content it does not own.
 * DR-01: a partial-result footer starts with the PARTIAL DATA marker and is
 * ours too; missing it left a stale partial notice after a complete refresh.
 */
export function isProvenanceFooter(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const body = value.startsWith(strings.provenance.partialDataPrefix)
    ? value.slice(strings.provenance.partialDataPrefix.length)
    : value;
  return body.startsWith(strings.provenance.source);
}

/** What a footer states about one execution. */
export interface ProvenanceFooterInput {
  /** Model label, or its id when no label is known. */
  model?: string | null;
  /** Persona label, or its id; omitted when no persona scoped the result. */
  persona?: string | null;
  /** The executed SemanticQuery JSON; supplies the filter/order segments. */
  semanticQuery?: string;
  /** Visible completeness label (`tableResultStatus().resultStatus`). */
  resultStatus?: string;
  partial: boolean;
  isoTimestamp: string;
}

/**
 * Build the footer text for one execution. Single source of truth for the
 * insert path and the refresh path, so a refreshed footer states the refreshed
 * result's persona and completeness in exactly the form an insert would.
 */
export function composeProvenanceFooter(input: ProvenanceFooterInput): string {
  const parts: string[] = [strings.provenance.source];
  if (input.model) parts.push(`${strings.provenance.model}: ${input.model}`);
  if (input.persona) parts.push(`${strings.provenance.viewingAs}: ${input.persona}`);
  parts.push(...buildQueryProvenanceParts(input.semanticQuery));
  if (input.resultStatus) parts.push(input.resultStatus);
  parts.push(formatProvenanceTimestamp(input.isoTimestamp));
  const text = parts.join(FOOTER_SEGMENT_SEPARATOR);
  return input.partial ? strings.provenance.partialDataPrefix + text : text;
}

/**
 * Read a labelled segment ("Model: Sales") back out of a footer we wrote.
 *
 * Bug-7397 R12-2: model and persona LABELS are not persisted in the table's
 * metadata (only ids are), so a refresh that keeps the same model/persona
 * recovers the human-readable label from the footer instead of downgrading it
 * to a raw id. Returns null when the segment is absent.
 */
export function footerSegmentValue(footer: string, label: string): string | null {
  const marker = `${FOOTER_SEGMENT_SEPARATOR}${label}: `;
  const start = footer.indexOf(marker);
  if (start < 0) return null;
  const from = start + marker.length;
  const end = footer.indexOf(FOOTER_SEGMENT_SEPARATOR, from);
  return end < 0 ? footer.slice(from) : footer.slice(from, end);
}

/**
 * Filter-operator display symbols. These are the wire-protocol operators the
 * query-router accepts, rendered as their universal comparison symbols. They
 * are not translatable prose (`=`, `>`, `in` read the same in every locale),
 * so they live here rather than in the i18n string table. An unmapped operator
 * falls back to its raw wire name.
 */
const OPERATOR_SYMBOLS: Record<string, string> = {
  eq: '=',
  ne: '!=',
  gt: '>',
  gte: '>=',
  lt: '<',
  lte: '<=',
  in: 'in',
  not_in: 'not in',
  contains: 'contains',
  between: 'between',
};

function operatorLabel(operator: string): string {
  return OPERATOR_SYMBOLS[operator] ?? operator;
}

/**
 * Build the "Filters: region = EU, US; amount > 100" summary. Returns null
 * when there are no filters, so the caller can omit the segment entirely
 * rather than print an empty "Filters:" label.
 */
export function buildFilterSummary(filters: FooterFilter[] | undefined): string | null {
  if (!filters || filters.length === 0) return null;
  const parts: string[] = [];
  for (const f of filters) {
    if (!f || !f.dimension) continue;
    if (f.namedSet) {
      parts.push(`${f.dimension} in ${f.namedSet.name}`);
      continue;
    }
    const op = operatorLabel(f.operator);
    const vals = Array.isArray(f.values) ? f.values : [];
    let valueStr = formatFilterValueList(vals.slice(0, MAX_VALUES_LISTED).map(value => String(value ?? '')));
    if (vals.length > MAX_VALUES_LISTED) {
      valueStr += `, +${vals.length - MAX_VALUES_LISTED}`;
    }
    parts.push(valueStr ? `${f.dimension} ${op} ${valueStr}` : `${f.dimension} ${op}`);
  }
  if (parts.length === 0) return null;
  return `${strings.provenance.filters}: ${parts.join('; ')}`;
}

/**
 * Build the "Sorted by: revenue desc, region asc" summary. Returns null when
 * no ordering was applied.
 */
export function buildOrderSummary(order: Record<string, 'asc' | 'desc'> | undefined): string | null {
  if (!order) return null;
  const entries = Object.entries(order);
  if (entries.length === 0) return null;
  const parts = entries.map(([field, dir]) => `${field} ${dir}`);
  return `${strings.provenance.sortedBy}: ${parts.join(', ')}`;
}

/**
 * Parse the metadata `semanticQuery` JSON string and build the ordered list of
 * provenance segments (filters, then ordering). Never throws — a malformed or
 * absent string yields an empty list so the footer degrades to its
 * model/persona/time form.
 */
export function buildQueryProvenanceParts(semanticQueryJson: string | undefined): string[] {
  if (!semanticQueryJson) return [];
  let parsed: ProvenanceQuery;
  try {
    parsed = JSON.parse(semanticQueryJson) as ProvenanceQuery;
  } catch {
    return [];
  }
  const parts: string[] = [];
  if (!parsed || typeof parsed !== 'object') return [];
  const measures = Array.isArray(parsed.measureFilters) ? parsed.measureFilters.flatMap(f =>
    f?.measureId ? [{ dimension: f.measureName || f.measureId, operator: f.operator, values: f.values }] : []) : [];
  const filterSummary = buildFilterSummary([...(Array.isArray(parsed.filters) ? parsed.filters : []), ...measures]);
  if (filterSummary) parts.push(filterSummary);
  const orderSummary = buildOrderSummary(parsed.order);
  if (orderSummary) parts.push(orderSummary);
  if (typeof parsed.limit === 'number' && parsed.limit > 0) {
    const label = parsed.limitIsUserRequested ? strings.provenance.requestedLimit : strings.provenance.rowLimit;
    parts.push(`${label}: ${parsed.limit}`);
  }
  return parts;
}
