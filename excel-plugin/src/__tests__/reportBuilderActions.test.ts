/**
 * Branch audit BA-01, BA-04 and BA-08: Report Builder consumer contracts.
 */
import { describe, it, expect, vi } from 'vitest';
import { planStaticMeasureInsert, zoneResultMeta, tableResultStatus, runRefreshValues } from '../utils/reportBuilderActions';
import { canInsertLocalPivot } from '../utils/resultCompleteness';
import { buildZoneQuery } from '../utils/zoneQuery';
import { strings } from '../i18n/strings';
import type { ZoneItem } from '../components/ReportBuilder/ZoneMappingGrid';
import type { Measure, Dimension } from '../types/tessallite';
import type { ResultMeta } from '@tessallite/shared-ui';

describe('BA-01 static single-measure insert', () => {
  it('refuses to write a denied COUNT-shaped zero', () => {
    const plan = planStaticMeasureInsert(
      { data: [{ orders: 0 }], security_rules_applied: ['__deny_all__'] },
      'orders',
    );
    expect(plan).toEqual({ kind: 'denied' });
  });

  it('writes a permitted zero as the number 0', () => {
    expect(planStaticMeasureInsert({ data: [{ orders: 0 }], security_rules_applied: [] }, 'orders'))
      .toEqual({ kind: 'write', value: 0 });
  });

  it.each([['123456789012345678'], [-12.5]])('preserves the returned scalar %s when inserting a measure', (value) => {
    expect(planStaticMeasureInsert({ data: [{ result: value }] }, 'result')).toEqual({ kind: 'write', value });
  });

  it('leaves the cell unchanged when the measure has no value and access was not denied', () => {
    expect(planStaticMeasureInsert({ data: [] }, 'orders')).toEqual({ kind: 'empty' });
  });
});

describe('BA-04 Report Builder completeness', () => {
  const serverMeta = (completeness: ResultMeta['completeness'], rows: number): ResultMeta => ({
    version: 1,
    result_id: 'r-1',
    completeness,
    overflow: completeness === 'partial',
    reasons: completeness === 'partial' ? ['query_row_limit'] : [],
    rows_returned: rows,
    effective_row_limit: 1000,
    limit_source: 'excel_query_max',
    user_requested_limit: null,
    total_rows: completeness === 'partial' ? null : rows,
    total_rows_lower_bound: completeness === 'partial' ? rows + 1 : rows,
  });
  const rows = (n: number) => Array.from({ length: n }, (_, i) => ({ g: i, amount: 1 }));

  it('keeps the server partial verdict and writes a persistent partial status', () => {
    const meta = zoneResultMeta({ data: rows(1000), has_more: true, complete: false, result_meta: serverMeta('partial', 1000) });
    expect(meta.completeness).toBe('partial');
    const status = tableResultStatus(meta, 1000);
    expect(status.resultCompleteness).toBe('partial');
    expect(status.resultStatus).toContain('Partial');
    expect(status.resultStatus).toContain('1,001');
    expect(canInsertLocalPivot(meta)).toBe(false);
  });

  it('does not flag an exactly-at-cap complete result as partial', () => {
    const meta = zoneResultMeta({ data: rows(1000), has_more: false, complete: true, result_meta: serverMeta('complete', 1000) });
    expect(meta.completeness).toBe('complete');
    expect(tableResultStatus(meta, 1000).resultStatus).toBe(strings.provenance.completeResult);
    expect(canInsertLocalPivot(meta)).toBe(true);
  });

  it('falls back to has_more/complete when result_meta is absent, never to a row count', () => {
    expect(zoneResultMeta({ data: rows(1000), has_more: true, complete: false }).completeness).toBe('partial');
    expect(zoneResultMeta({ data: rows(1000), has_more: false, complete: true }).completeness).toBe('complete');
    expect(zoneResultMeta({ data: rows(1000) }).completeness).toBe('unknown');
    expect(canInsertLocalPivot(zoneResultMeta({ data: rows(30) }))).toBe(false);
  });

  const measures = [{ id: 'm', name: 'amount', display_name: 'Amount', default_agg: 'sum', measure_type: 'standard' } as Measure];
  const dimensions = [{ id: 'd', name: 'g', display_name: 'G', data_type: 'text', source_type: 'dim' } as Dimension];
  const items: ZoneItem[] = [
    { id: 'm', name: 'Amount', zone: 'values' },
    { id: 'd', name: 'G', zone: 'rows' },
  ];

  it('sends no limit without a top-N so the server applies the Excel extraction allowance', () => {
    const q = buildZoneQuery(items, { measures, dimensions })!;
    expect(q.limit).toBeUndefined();
    expect(q.limitIsUserRequested).toBeUndefined();
  });

  it('sends an explicit top-N as a user-requested limit', () => {
    const q = buildZoneQuery(items, { measures, dimensions }, 10)!;
    expect(q.limit).toBe(10);
    expect(q.limitIsUserRequested).toBe(true);
  });
});

describe('BA-08 Refresh values lifecycle', () => {
  it('reports a requested recalculation on success, never "refreshed"', async () => {
    const notify = vi.fn();
    const pending: boolean[] = [];
    const outcome = await runRefreshValues(() => Promise.resolve(), notify, { current: false }, p => pending.push(p));
    expect(outcome).toBe('requested');
    expect(notify).toHaveBeenLastCalledWith(strings.toasts.refreshValuesRequested, 'success', expect.any(Object));
    expect(pending).toEqual([true, false]);
  });

  it('surfaces a sync rejection as a persistent error with a working retry', async () => {
    const notify = vi.fn();
    const refresh = vi.fn()
      .mockRejectedValueOnce(new Error('sync failed'))
      .mockResolvedValueOnce(undefined);
    const inFlight = { current: false };
    const outcome = await runRefreshValues(refresh, notify, inFlight);
    expect(outcome).toBe('failed');
    expect(inFlight.current).toBe(false);
    const [message, severity, options] = notify.mock.calls[notify.mock.calls.length - 1];
    expect(message).toBe(strings.toasts.refreshValuesFailed);
    expect(severity).toBe('error');
    expect(options.actionLabel).toBe(strings.app.retry);

    options.onAction();
    await vi.waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
    await vi.waitFor(() =>
      expect(notify).toHaveBeenLastCalledWith(strings.toasts.refreshValuesRequested, 'success', expect.any(Object)));
  });

  it('does not start a second refresh while one is in flight', async () => {
    let release!: () => void;
    const refresh = vi.fn(() => new Promise<void>(r => { release = r; }));
    const notify = vi.fn();
    const inFlight = { current: false };
    const first = runRefreshValues(refresh, notify, inFlight);
    expect(await runRefreshValues(refresh, notify, inFlight)).toBe('already_running');
    expect(refresh).toHaveBeenCalledTimes(1);
    release();
    expect(await first).toBe('requested');
  });
});
