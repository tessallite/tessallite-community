/**
 * Bug-7392: Normalize agent-service semantic_query to the plugin's
 * SemanticQuery shape for safe re-fetch.
 *
 * The agent-service produces semantic_query with:
 *   - where:  [{name, op, value}]       (agent tool-call schema)
 *   - having: [{name, op, value}]
 *   - sort:   [{name, direction}]
 *   - limit:  number
 *
 * The plugin's SemanticQuery (types/tessallite.ts) expects:
 *   - filters: [{dimension, operator, values}]
 *   - order:   Record<string, 'asc' | 'desc'>
 *   - limit:   number
 *
 * And executeQuery (api/queryRouter.ts) maps filters.dimension -> dimension,
 * filters.operator -> operator, and order -> order_by for the wire format.
 *
 * Without normalization the cast `turn.semantic_query as SemanticQuery`
 * silently drops where/having/sort, causing the re-fetch to POST
 * measures + dimensions ONLY -- inserting UNFILTERED numbers labeled
 * as the filtered query (WRONG NUMBERS).
 */
import type { SemanticQuery, QueryFilter } from '../types/tessallite';

/**
 * A single agent-side where/having filter entry.
 * Shape: {name: string, op: string, value: scalar | scalar[]}.
 */
interface AgentFilter {
  name: string;
  op: string;
  value?: unknown;
}

/**
 * A single agent-side sort entry.
 * Shape: {name: string, direction: 'asc' | 'desc'}.
 */
interface AgentSortEntry {
  name: string;
  direction?: string;
}

/**
 * Convert an agent-side filter entry ({name, op, value}) to the plugin's
 * QueryFilter ({dimension, operator, values}).
 */
function convertFilter(f: AgentFilter): QueryFilter {
  const values: string[] = [];
  if (f.value !== undefined && f.value !== null) {
    if (Array.isArray(f.value)) {
      values.push(...f.value.map(String));
    } else {
      values.push(String(f.value));
    }
  }
  return {
    dimension: f.name,
    operator: f.op,
    values: values.length > 0 ? values : undefined,
  };
}

/**
 * R3-06B: true when a where/having entry uses a predicate form the plugin
 * cannot faithfully represent (OR, NOT, function-on-column, nested groups).
 * Flat {name, op, value} entries are representable; anything else is not.
 */
function hasUnsupportedPredicates(obj: Record<string, unknown>): boolean {
  for (const key of ['where', 'having', 'where_refs', 'having_refs']) {
    const arr = obj[key];
    if (!Array.isArray(arr)) continue;
    for (const entry of arr) {
      if (!entry || typeof entry !== 'object') continue;
      const e = entry as Record<string, unknown>;
      if ('or' in e || 'not' in e || 'and' in e || 'fn' in e || 'function' in e) {
        return true;
      }
      if (!('name' in e) || !('op' in e)) {
        return true;
      }
    }
  }
  return false;
}

/**
 * Normalize an agent-service semantic_query dict into the plugin's
 * SemanticQuery type, preserving where/having as filters and sort as order.
 *
 * If the input already uses the plugin schema (has `filters` / `order`),
 * those are kept as-is. Both schemas' fields are merged so the function
 * is idempotent and tolerant of mixed shapes.
 *
 * Returns null when the semantic_query contains predicate forms the plugin
 * cannot faithfully replay (R3-06B). The caller must block the re-fetch
 * rather than silently dropping scope.
 */
export function normalizeAgentSemanticQuery(raw: unknown): SemanticQuery | null {
  if (!raw || typeof raw !== 'object') {
    return { measures: [], dimensions: [] };
  }

  const obj = raw as Record<string, unknown>;
  // Expressions and derived grain must be declared unsupported before the
  // producer drops them. Never replay a smaller projection as the answer.
  if (obj.replayable === false
    || Array.isArray(obj.projection_refs) && obj.projection_refs.length > 0
    || Array.isArray(obj.dimension_refs) && obj.dimension_refs.some(
      ref => !ref || typeof ref !== 'object' || (ref as Record<string, unknown>).is_bare !== true,
    )) return null;

  // R3-06B: block re-fetch when the original query used structured
  // predicates (OR/NOT/function) that the plugin cannot represent.
  if (hasUnsupportedPredicates(obj)) {
    return null;
  }

  // --- measures / dimensions (shared field names) ---
  const measures = Array.isArray(obj.measures)
    ? (obj.measures as string[])
    : [];
  const dimensions = Array.isArray(obj.dimensions)
    ? (obj.dimensions as string[])
    : [];

  // R5-04: HAVING entries are aggregate thresholds that must go through
  // the measureFilters channel, not ordinary dimension filters. The
  // normalizer cannot reconstruct the required effectiveAggregation
  // metadata, so block replay when HAVING entries exist rather than
  // silently converting them into pre-aggregation WHERE filters.
  if (Array.isArray(obj.having) && obj.having.length > 0) {
    return null;
  }

  // --- filters ---
  // Prefer existing `filters` if present (plugin schema); fall back to
  // agent's `where` (dimension filters only; having is handled above).
  let filters: QueryFilter[] | undefined;
  if (Array.isArray(obj.filters) && obj.filters.length > 0) {
    filters = obj.filters as QueryFilter[];
  } else {
    const merged: QueryFilter[] = [];
    if (Array.isArray(obj.where)) {
      for (const f of obj.where) {
        if (f && typeof f === 'object' && 'name' in f && 'op' in f) {
          merged.push(convertFilter(f as AgentFilter));
        }
      }
    }
    if (merged.length > 0) {
      filters = merged;
    }
  }

  // --- order ---
  // Prefer existing `order` if present (plugin schema); fall back to
  // agent's `sort` array.
  let order: Record<string, 'asc' | 'desc'> | undefined;
  if (obj.order && typeof obj.order === 'object' && !Array.isArray(obj.order)) {
    order = obj.order as Record<string, 'asc' | 'desc'>;
  } else if (Array.isArray(obj.sort)) {
    const converted: Record<string, 'asc' | 'desc'> = {};
    for (const s of obj.sort) {
      if (s && typeof s === 'object' && 'name' in s) {
        const entry = s as AgentSortEntry;
        const dir = entry.direction === 'asc' ? 'asc' : 'desc';
        converted[entry.name] = dir;
      }
    }
    if (Object.keys(converted).length > 0) {
      order = converted;
    }
  }

  // --- limit ---
  const limit = typeof obj.limit === 'number' ? obj.limit : undefined;

  // --- model_id (R3-06C) ---
  const modelId = typeof obj.model_id === 'string' ? obj.model_id : undefined;

  return {
    measures,
    dimensions,
    filters,
    order,
    limit,
    // Historical Agent limit_explicit meant "present in LLM output", not
    // proven user intent. Keep its bound without upgrading its provenance.
    ...(typeof obj.limitIsUserRequested === 'boolean'
      ? { limitIsUserRequested: obj.limitIsUserRequested }
      : {}),
    modelId,
  };
}
