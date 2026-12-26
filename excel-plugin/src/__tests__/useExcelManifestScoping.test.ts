/**
 * Bug-6363 / F-025-16 — hook-level manifest scoping.
 *
 * The staleness scoping fix lives in workbookMetadata (entries are compared only
 * against the model + workbook they were inserted into). But the useExcel insert
 * hooks used to call trackEntityUsage WITHOUT a modelId, so entity-formula and
 * scorecard inserts wrote UNSCOPED manifest entries. Unscoped entries are treated
 * as legacy/global and get flagged "Deleted from source" the moment a different
 * model is loaded.
 *
 * This guards the wiring at the boundary that failed: an entity inserted through
 * the hook while model A is active must be scoped to model A, so loading model B
 * never reports it as deleted.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { useExcel } from '../hooks/useExcel';
import {
  getEntityManifest,
  trackEntityUsage,
  checkStaleEntities,
  _resetWorkbookIdCache,
} from '../utils/workbookMetadata';

let occupied = false;
let hostFails = false;

// Minimal Excel range stub: empty target unless a test sets `occupied` (so the
// overwrite-confirm is skipped), a stable address, and no-op setters.
function makeRange(): Record<string, unknown> {
  return {
    rowIndex: 0,
    columnIndex: 0,
    address: 'Sheet1!A1',
    values: [[occupied ? 'KPI' : '']],
    formulas: [['']],
    conditionalFormats: { add: () => {
      if (hostFails) throw new Error('write failed');
      return { iconSetOrNullObject: {} };
    } },
    format: { font: { bold: false }, fill: { color: '' } },
    load: () => {},
  };
}

function makeContext() {
  // Bug-7397 R12-1: the hook now resolves a PINNED target from one host sample
  // and writes through `worksheets.getItem(<pinned sheet>)`, so the stub must
  // expose getItem as well as getActiveWorksheet.
  const sheet = { getRangeByIndexes: () => makeRange(), getRange: () => makeRange() };
  return {
    workbook: {
      worksheets: { getActiveWorksheet: () => sheet, getItem: () => sheet },
      getSelectedRange: () => makeRange(),
      names: { items: [], load: () => {}, add: () => ({ comment: '' }), getItemOrNullObject: () => ({ delete: () => {} }) },
    },
    sync: async () => {},
  };
}

describe('Bug-6363 — useExcel scopes inserted manifest entries to the active model', () => {
  const storage = new Map<string, string>();
  const settingsStore = new Map<string, unknown>();

  beforeEach(() => {
    occupied = false;
    hostFails = false;
    storage.clear();
    settingsStore.clear();
    _resetWorkbookIdCache();

    vi.stubGlobal('Excel', {
      run: async (cb: (ctx: unknown) => Promise<unknown>) => cb(makeContext()),
      ConditionalFormatType: { iconSet: 'iconSet' },
      IconSet: { threeTrafficLights1: 'threeTrafficLights1' },
      ConditionalFormatIconRuleType: { number: 'number' },
      ConditionalIconCriterionOperator: { greaterThanOrEqual: 'gte' },
    });
    vi.stubGlobal('OfficeRuntime', {
      storage: {
        getItem: async (k: string) => storage.get(k) ?? null,
        setItem: async (k: string, v: string) => { storage.set(k, v); },
        removeItem: async (k: string) => { storage.delete(k); },
      },
    });
    vi.stubGlobal('Office', {
      context: {
        document: {
          settings: {
            get: (k: string) => settingsStore.get(k) ?? null,
            set: (k: string, v: unknown) => { settingsStore.set(k, v); },
            saveAsync: (cb: (result: { status: string }) => void) => cb({ status: 'succeeded' }),
          },
        },
      },
    });
  });

  it('tags a named-set insert with the hook-supplied model id', async () => {
    const { result } = renderHook(() => useExcel(undefined, undefined, 'model-A'));

    await result.current.insertNamedSetAsFormulas(
      { id: 'ns-1', name: 'top_products', display_name: 'Top Products', expression: '{...}', updated_at: '2026-01-01' },
      'Tessallite',
      3,
    );

    const manifest = await getEntityManifest();
    const entry = manifest.entries.find(e => e.id === 'ns-1');
    expect(entry?.modelId).toBe('model-A');
    expect(entry?.workbookId).toBeTruthy();
  });

  it('does not report a hook-inserted entity as deleted when a different model is loaded', async () => {
    const { result } = renderHook(() => useExcel(undefined, undefined, 'model-A'));

    await result.current.insertNamedSetAsFormulas(
      { id: 'ns-1', name: 'top_products', display_name: 'Top Products', expression: '{...}', updated_at: '2026-01-01' },
      'Tessallite',
      3,
    );

    // Model B is now loaded with its own entities; the model-A named set must NOT
    // surface as "deleted" — that was the spurious warning the fix removes.
    const stale = await checkStaleEntities(
      [{ id: 'kpi-b', type: 'kpi', certification_status: 'certified' }],
      'model-B',
    );
    expect(stale).toEqual([]);
  });

  const card = (...ids: string[]) => ids.map(id => ({
    id, name: id, display_name: null, valueMeasureName: null, goalMeasureName: null,
    cubeEligibility: 'composite_expression' as const, evaluatedValue: 1, evaluatedGoal: 2, evaluatedStatus: 1,
  }));
  const locations = async (id: string) =>
    (await getEntityManifest()).entries.find(entry => entry.id === id)?.cellLocations;

  it('releases the KPIs of a scorecard that a new scorecard replaces', async () => {
    const { result } = renderHook(() => useExcel(async () => true, undefined, 'model-A'));
    await result.current.insertKpiScorecard(card('old', 'kept-elsewhere', 'below'), 'Tessallite');
    await trackEntityUsage('kpi', 'kept-elsewhere', 'Kept', 'Sheet1!H9', undefined, undefined, 'model-A');
    await trackEntityUsage('named_set', 'list', 'List', 'Sheet1!A1', undefined, undefined, 'model-A');
    occupied = true;
    await result.current.insertKpiScorecard(card('new', 'second'), 'Tessallite');

    expect(await locations('old')).toBeUndefined();
    expect(await locations('kept-elsewhere')).toEqual(['Sheet1!H9']);
    // The new scorecard has two rows, so the third old row is still on the sheet.
    expect(await locations('below')).toEqual(['Sheet1!A1']);
    expect(await locations('list')).toEqual(['Sheet1!A1']);
    expect(await locations('new')).toEqual(['Sheet1!A1']);
    const stale = await checkStaleEntities(['new', 'second', 'kept-elsewhere', 'below'].map(id =>
      ({ id, type: 'kpi' as const, certification_status: 'certified' })), 'model-A');
    expect(stale.map(item => item.entry.id)).toEqual(['list']);
  });

  it.each(['refused', 'failed'])('keeps the scorecard registration when the replacement is %s', async (outcome) => {
    const { result } = renderHook(() => useExcel(async () => outcome !== 'refused', undefined, 'model-A'));
    await result.current.insertKpiScorecard(card('old'), 'Tessallite');
    occupied = true;
    hostFails = outcome === 'failed';
    await result.current.insertKpiScorecard(card('new'), 'Tessallite').catch(() => null);

    expect(await locations('old')).toEqual(['Sheet1!A1']);
    expect(await locations('new')).toBeUndefined();
  });
});
