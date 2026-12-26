import { rowSecurityDeniedAll } from "./rowSecurity";
import limits from "./drillLimits.json";

// Mirrors the wire limit owned by shared/drill_limits.py.
export const DRILL_PAGE_LIMIT = limits.maxRowsPerRequest;
export const DRILL_PAGE_SIZES = [...limits.pageSizes, DRILL_PAGE_LIMIT];
export const DRILL_DEFAULT_SIZE = DRILL_PAGE_SIZES[0];

interface DrillPage {
  columns: string[];
  rows: Record<string, unknown>[];
  page: { has_more: boolean; next_cursor?: string | null };
  truncated?: boolean;
  complete?: boolean;
  project_id?: string | null;
  model_id?: string;
  persona_id?: string | null;
  security_rules_applied?: string[];
}

/** A default persona can change between requests. */
function sameIdentity(first: DrillPage, next: DrillPage) {
  return first.model_id === next.model_id && first.persona_id === next.persona_id
    && first.project_id === next.project_id;
}

class DrillIdentityChanged extends Error {}

export function checkDrillIdentity(origin: DrillPage, page: DrillPage) {
  if (!sameIdentity(origin, page)) throw new DrillIdentityChanged();
}

export function drillAccessChanged(error: unknown) {
  const failure = error as { status?: number; response?: { status?: number } };
  return error instanceof DrillIdentityChanged || (failure?.response?.status ?? failure?.status) === 403;
}

export function sameDrillScope(first: DrillPage, next: DrillPage) {
  return sameIdentity(first, next) && JSON.stringify(first.columns) === JSON.stringify(next.columns);
}

/** Start at the cell, even when the user is viewing a later page. Never
 * publish a prefix as the full result if continuation or access is lost. */
export async function collectDrillRows<T extends DrillPage>(
  origin: DrillPage,
  fetchPage: (cursor?: string) => Promise<T | undefined>,
  current: () => boolean,
) {
  const seen = new Set<string>();
  const rows: DrillPage["rows"] = [];
  let first: T | undefined;
  let cursor: string | undefined;
  while (current()) {
    const result = await fetchPage(cursor);
    if (!current() || !result) return;
    checkDrillIdentity(origin, result);
    if (rowSecurityDeniedAll(result)) return { status: "denied" as const };
    first ??= result;
    if (result.truncated || !sameDrillScope(first, result)
      || (!result.page.has_more && result.complete === false)
      || (cursor && !result.rows.length)) break;
    rows.push(...result.rows);
    if (!result.page.has_more) return { status: "complete" as const, first, rows };
    cursor = result.page.next_cursor ?? undefined;
    if (!cursor || !result.rows.length || seen.has(cursor)) break;
    seen.add(cursor);
  }
  return { status: "incomplete" as const };
}

/** Web errors carry an Axios response, add-in errors carry the body directly. */
export function drillModelChanged(error: unknown): boolean {
  const failure = error as { status?: number; body?: unknown; response?: { status?: number; data?: unknown } };
  const body = (failure?.response?.data ?? failure?.body) as { detail?: unknown } | undefined;
  return (failure?.response?.status ?? failure?.status) === 409
    && body?.detail === "Deployed model changed; reload its field surface";
}
