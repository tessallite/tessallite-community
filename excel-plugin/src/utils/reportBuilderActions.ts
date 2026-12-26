/**
 * Report Builder action decisions (branch audit BA-01, BA-04, BA-08).
 *
 * Pure or dependency-injected so each consumer contract is unit-testable
 * without mounting the Report Builder or an Office host.
 */
import type { ResultMeta } from '@tessallite/shared-ui';
import { kpiFormulaNumber } from './measureValues';
import { kpiWorksheetOutcome } from './kpiValue';
import { EXCEL_NA_ERROR, type WorksheetErrorValue } from './dataTypes';
import type { ExecuteResponse, KpiEvaluateResponse } from '../types/tessallite';
import { rowSecurityDeniedAll } from './rowSecurity';
import { strings, templates } from '../i18n/strings';

export type StaticMeasureInsertPlan =
  | { kind: 'denied' }
  | { kind: 'empty' }
  | { kind: 'write'; value: string | number };

/**
 * BA-01: decide what a static single-measure insert writes. A row-security
 * deny-all is an HTTP-success response whose COUNT-shaped measure is 0; it
 * must never be written as a business zero. A permitted zero is written.
 */
export function planStaticMeasureInsert(
  result: Pick<ExecuteResponse, 'data' | 'security_rules_applied'>,
  measureName: string,
): StaticMeasureInsertPlan {
  if (rowSecurityDeniedAll(result)) return { kind: 'denied' };
  // Plugin Execute serializes numeric measures as numbers.
  const raw = result.data?.[0]?.[measureName];
  if (raw == null || raw === '') return { kind: 'empty' };
  const value = typeof raw === 'number' ? raw : String(raw);
  return { kind: 'write', value };
}

export type StaticKpiProperty = 'value' | 'status' | 'trend';

/**
 * Bug-10611: the cell value a static KPI value/status/trend insert writes.
 * A number stays a number: insertLiteral escapes text that starts with - (a
 * formula trigger), so a stringified -5 would otherwise land as text. Missing
 * values and statuses retain the literal "#N/A" representation; an unavailable
 * trend emits the native Excel #N/A error sentinel.
 */
export function staticKpiCellValue(
  raw: number | string | null | undefined,
  property: 'trend',
): string | number | WorksheetErrorValue;
export function staticKpiCellValue(
  raw: number | string | null | undefined,
  property: 'value' | 'status',
): string | number;
export function staticKpiCellValue(
  raw: number | string | null | undefined,
  property: StaticKpiProperty,
): string | number | WorksheetErrorValue;
export function staticKpiCellValue(
  raw: number | string | null | undefined,
  property: StaticKpiProperty,
): string | number | WorksheetErrorValue {
  if (raw === null || raw === undefined) {
    return property === 'trend' ? EXCEL_NA_ERROR : '#N/A';
  }
  return typeof raw === 'number' ? raw : String(raw);
}

/**
 * The router considers a Top N complete for the requested limit. In Report
 * Builder, the router's overflow probe also determines whether the returned
 * rows cover the full matching population for worksheet totals.
 */
export function zoneResultMeta(
  result: Pick<ExecuteResponse, 'data' | 'row_limit' | 'has_more' | 'complete' | 'result_meta'>,
): ResultMeta {
  const meta = result.result_meta;
  if (meta) {
    if (meta.completeness === 'complete' && result.has_more === true) {
      return {
        ...meta,
        completeness: 'partial',
        overflow: true,
        reasons: [...meta.reasons, meta.limit_source === 'user_requested' ? 'user_requested_limit' : 'query_row_limit'],
        total_rows: null,
        total_rows_lower_bound: (meta.rows_returned ?? result.data.length) + 1,
      };
    }
    return meta;
  }
  const rows = result.data?.length ?? 0;
  const completeness: ResultMeta['completeness'] =
    result.has_more === true ? 'partial' : result.complete === true ? 'complete' : 'unknown';
  return {
    version: 1,
    result_id: null,
    completeness,
    overflow: completeness === 'partial' ? true : completeness === 'complete' ? false : null,
    reasons: completeness === 'unknown' ? ['missing_completeness_metadata'] : [],
    rows_returned: rows,
    effective_row_limit: result.row_limit ?? null,
    limit_source: 'unknown',
    user_requested_limit: null,
    total_rows: completeness === 'complete' ? rows : null,
    total_rows_lower_bound: completeness === 'partial' ? rows + 1 : completeness === 'complete' ? rows : null,
  };
}

/**
 * The persistent worksheet status written with an inserted table. Shared by
 * the Ask and Report Builder table inserts so both state completeness the
 * same way.
 */
export function tableResultStatus(
  meta: ResultMeta | null | undefined,
  rowCount: number,
  { showRequestedLimit = false }: { showRequestedLimit?: boolean } = {},
): { resultStatus: string; resultCompleteness: ResultMeta['completeness']; resultId?: string } {
  const completeness = meta?.completeness ?? 'unknown';
  const statusLabel = completeness === 'partial'
    ? templates.provenance.partialResult(
        meta?.rows_returned ?? rowCount,
        meta?.total_rows_lower_bound ?? rowCount,
      )
    : completeness === 'complete'
      ? strings.provenance.completeResult
      : strings.provenance.unknownResult;
  const limit = meta?.user_requested_limit;
  const resultStatus = showRequestedLimit && limit != null
    ? `${statusLabel} · ${templates.reportBuilder.topNLimit(limit)}`
    : statusLabel;
  return { resultStatus, resultCompleteness: completeness, resultId: meta?.result_id ?? undefined };
}

export type RefreshValuesOutcome = 'requested' | 'failed' | 'already_running';

type Notify = (
  message: string,
  severity: 'success' | 'error' | 'info' | 'warning',
  options?: { key?: string; actionLabel?: string; onAction?: () => void },
) => void;

const REFRESH_VALUES_TOAST_KEY = 'report-builder-refresh-values';

/**
 * BA-08: the Refresh values action with an awaited lifecycle. The lower-level
 * refresh rejects when the cache-generation write or the Excel recalculation
 * sync fails; that rejection becomes a persistent error with a retry action.
 * Success reports that recalculation was requested, not that values were
 * refreshed, because completion of each cell is not observed here.
 * `inFlight` is a caller-owned ref so repeated clicks cannot start parallel
 * refreshes with contradictory feedback.
 */
export async function runRefreshValues(
  refresh: () => Promise<void>,
  notify: Notify,
  inFlight: { current: boolean },
  onPendingChange?: (pending: boolean) => void,
): Promise<RefreshValuesOutcome> {
  if (inFlight.current) {
    notify(strings.toasts.refreshingValues, 'info', { key: REFRESH_VALUES_TOAST_KEY });
    return 'already_running';
  }
  inFlight.current = true;
  onPendingChange?.(true);
  notify(strings.toasts.refreshingValues, 'info', { key: REFRESH_VALUES_TOAST_KEY });
  try {
    await refresh();
    notify(strings.toasts.refreshValuesRequested, 'success', { key: REFRESH_VALUES_TOAST_KEY });
    return 'requested';
  } catch {
    notify(strings.toasts.refreshValuesFailed, 'error', {
      key: REFRESH_VALUES_TOAST_KEY,
      actionLabel: strings.app.retry,
      onAction: () => { void runRefreshValues(refresh, notify, inFlight, onPendingChange); },
    });
    return 'failed';
  } finally {
    inFlight.current = false;
    onPendingChange?.(false);
  }
}

export function kpiWorksheetFailure(
  evaluation?: KpiEvaluateResponse,
  properties: readonly ('value' | 'goal')[] = ['value', 'goal'],
  goalLiteral?: number | null,
): string | null {
  switch (kpiWorksheetOutcome(evaluation)) {
    case 'ok': {
      const original = evaluation?.wire ?? evaluation;
      try {
        for (const property of properties) {
          const value = original?.[property] ?? (property === 'goal' ? goalLiteral : null);
          if (value != null) kpiFormulaNumber(value);
        }
      } catch (error) {
        return error instanceof Error ? error.message : strings.kpiCard.evaluationFailed;
      }
      return null;
    }
    case 'withheld': return strings.kpiCard.unavailable;
    case 'restricted': return strings.toasts.queryRowSecurityDenied;
    default: return evaluation?.evaluation_failure_reason || strings.kpiCard.evaluationFailed;
  }
}
