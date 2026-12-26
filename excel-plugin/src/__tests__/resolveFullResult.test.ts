/**
 * Bug-6357-A / Bug-6357-B: resolveFullResult discriminated-result tests.
 *
 * These tests exercise the resolveFullResult logic extracted from App.tsx to
 * verify that:
 *  (A) Each insert path (table, chart, pivot) shows exactly ONE correct toast
 *      per scenario — no misleading double-toast when truncation is blocked.
 *  (B) When re-fetch succeeds but returns empty rows for a truncated sample,
 *      the code blocks the insert (does not silently fall back to the partial
 *      50-row sample).
 *
 * The tests directly exercise the resolveFullResult logic via a minimal
 * extraction that mirrors App.tsx's implementation, mocking executeQuery and
 * showToast to verify side-effects.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import type { ResultMeta, TurnResponse } from '@tessallite/shared-ui';
import { toTurnResponse } from '@tessallite/shared-ui/utils/chatWire';
import { installExcelShim } from '../../tests-harness/lib/excelShim';
import { useExcel } from '../hooks/useExcel';
import { templates, strings } from '../i18n/strings';
import { resolveAgentChartPlan, resolveFullResult as resolveProduction } from '../utils/resolveFullResult';

// ---------------------------------------------------------------------------
// Mock executeQuery -- we control it per-test via mockImplementation
// ---------------------------------------------------------------------------
const mockExecuteQuery = vi.fn();
vi.mock('../api/queryRouter', () => ({
  executeQuery: (...args: unknown[]) => mockExecuteQuery(...args),
}));

// ---------------------------------------------------------------------------
// showToast spy
// ---------------------------------------------------------------------------
const showToast = vi.fn();

// Exercise the same function the App insert handlers call.
type ResolveResult =
  | { status: 'ok'; headers: string[]; rows: (string | number)[][] }
  | { status: 'blocked' }
  | { status: 'empty' };
const resolveFullResult = (turn: TurnResponse, options: Parameters<typeof resolveProduction>[1]) =>
  resolveProduction(turn, options, showToast);

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function makeTurn(overrides: Partial<TurnResponse> = {}): TurnResponse {
  return {
    id: 'turn-1',
    conversation_id: 'conv-1',
    turn_index: 0,
    user_message: 'show sales',
    answer_text: 'Here are the results',
    status: 'complete',
    latency_ms: 100,
    thought_summary: null,
    semantic_query: { measures: ['amount'], dimensions: ['region'] },
    routed_sql: null,
    route: null,
    citations: null,
    user_feedback: null,
    judge_verdict: null,
    judge_reasoning: null,
    judge_metrics: null,
    guardrail_actions: null,
    usage_input_tokens: null,
    usage_output_tokens: null,
    rendered_output: null,
    llm_plan: null,
    query_result_rows: null,
    query_result_sample: null,
    calculation_steps: null,
    chart_type: null,
    provider: null,
    judge_pending: undefined,
    ...overrides,
  };
}

const DEFAULT_OPTS = { projectId: 'p1', modelId: 'm1', activePersonaId: null };

const SAMPLE_3_ROWS = [
  { region: 'US', amount: 100 },
  { region: 'UK', amount: 200 },
  { region: 'DE', amount: 300 },
];

beforeEach(() => {
  vi.clearAllMocks();
});

const completePreview: ResultMeta = {
  version: 1, result_id: 'result', completeness: 'complete', overflow: false, reasons: [],
  rows_returned: 3, effective_row_limit: 100, limit_source: 'system_default',
  user_requested_limit: null, total_rows: 3, total_rows_lower_bound: 3,
};

it.each(['missing formats', 'incomplete extract', 'unverified currency'] as const)(
  'blocks chart insertion with a clear notice for %s', async reason => {
    const meta = completePreview;
    const turn = makeTurn({
      query_result_rows: 3, query_result_sample: SAMPLE_3_ROWS.slice(0, 1), result_meta: meta,
      rendered_output: JSON.stringify({
        kind: 'tessallite.visual.v1', renderer: 'echarts', chart_type: 'bar',
        columns: ['region', 'amount'], rows: SAMPLE_3_ROWS.slice(0, 1),
        measure_formats: { amount: 'currency' },
        currency_code: 'USD',
      }),
      llm_plan: { query: { measures: ['amount'] } },
    });
    mockExecuteQuery.mockResolvedValueOnce({
      data: SAMPLE_3_ROWS,
      result_meta: reason === 'incomplete extract' ? { ...meta, completeness: 'partial' } : meta,
      ...(reason === 'missing formats' ? {} : {
        chart_formats: { measure_formats: { amount: 'currency' }, worksheet_formats: {}, currency_code: 'EUR' },
      }),
    });
    const plan = await resolveAgentChartPlan(turn, (saved, includeChartMembers) =>
      resolveFullResult(saved, { ...DEFAULT_OPTS, includeChartMembers }), showToast);

    expect(plan).toBeNull();
    expect(showToast.mock.calls).toEqual([[
      reason === 'incomplete extract' ? strings.toasts.resultCompletenessRequired : strings.toasts.chartFormatsUnavailable,
      'warning',
    ]]);
  },
);

it.each(['re-extracted', 'retained', 'retained and wider'] as const)(
  'charts only returned numbers from a %s result and keeps text measures as text', async source => {
    const refetch = source === 're-extracted';
    const meta: ResultMeta = {
      version: 1, result_id: 'result', completeness: 'complete', overflow: false, reasons: [],
      rows_returned: 2, effective_row_limit: 100, limit_source: 'system_default',
      user_requested_limit: null, total_rows: 2, total_rows_lower_bound: 2,
    };
    // The retained answer declares its exact decimal Rate; the extraction sends it as a number.
    const sample = [
      { Region: 'A', Revenue: 100, Rate: '12.50', Reference: '0042' },
      { Region: 'B', Revenue: 200, Rate: '7.25', Reference: '0073' },
    ];
    const turn = makeTurn({
      semantic_query: { measures: ['Revenue', 'Rate', 'Reference'], dimensions: ['Region'] },
      citations: [
        { kind: 'dimension', name: 'Region', display_name: 'Region' },
        { kind: 'measure', name: 'Revenue', display_name: 'Revenue' },
        { kind: 'measure', name: 'Rate', display_name: 'Rate' },
        { kind: 'measure', name: 'Reference', display_name: 'Reference' },
      ] as TurnResponse['citations'],
      query_result_rows: 2, query_result_sample: sample,
      result_meta: { ...meta, decimal_columns: ['Rate'] },
      rendered_output: JSON.stringify({
        kind: 'tessallite.visual.v1', renderer: 'echarts', chart_type: 'grouped_bar',
        // A chart can leave out a column of its answer.
        columns: ['Region', 'Revenue', 'Rate', ...(source === 'retained and wider' ? [] : ['Reference'])],
        rows: sample.slice(0, 1),
      }),
    });
    if (refetch) {
      mockExecuteQuery.mockResolvedValueOnce({
        data: sample.map(row => ({ ...row, Rate: Number(row.Rate) })),
        result_meta: meta,
        chart_formats: {
          measure_formats: { Revenue: null, Rate: null, Reference: null },
          worksheet_formats: {}, currency_semantics: 'not_applicable',
        },
      });
    }
    let records: Record<string, unknown>[] | undefined;
    const plan = await resolveAgentChartPlan(turn, async (saved, includeChartMembers) => {
      const resolved = await resolveFullResult(saved, {
        ...DEFAULT_OPTS, includeChartMembers, ...(refetch ? { scope: { factGroupId: 'fg-1' } } : {}),
      });
      if (resolved.status === 'ok') records = resolved.chartResult?.rows;
      return resolved;
    }, showToast);

    expect(mockExecuteQuery).toHaveBeenCalledTimes(refetch ? 1 : 0);
    expect(plan).toMatchObject({
      headers: ['Region', 'Revenue', 'Rate'],
      rows: [['A', 100, 12.5], ['B', 200, 7.25]],
    });
    expect(records?.map(row => row.Reference)).toEqual(['0042', '0073']);
  },
);

it.each(['complete sample', 'refetched result'] as const)(
  'writes declared dates, exact decimal members and literal identifiers from a %s to sheets and local PivotTables',
  async source => {
    const refetch = source === 'refetched result';
    const record = { identifier: '12.50', posted: '2024-01-01', rate: '12.50', amount: 7, constructor: false };
    const rowCount = refetch ? 3 : 1;
    const meta: ResultMeta = {
      version: 1, result_id: 'result', completeness: 'complete', overflow: false, reasons: [],
      rows_returned: rowCount, effective_row_limit: 100, limit_source: 'system_default',
      user_requested_limit: null, total_rows: rowCount, total_rows_lower_bound: rowCount,
    };
    if (refetch) {
      mockExecuteQuery.mockResolvedValueOnce({
        data: [
          { posted: record.posted, identifier: record.identifier, rate: record.rate, amount: record.amount, constructor: false },
          { posted: '2024-01-02', identifier: '0042', rate: '123456789012345.6', amount: 8 },
          { posted: '2024-01-02', identifier: '1E-309', rate: '1E-309', amount: 9 },
        ],
        result_meta: meta,
        annotation: {
          dimensions: {
            posted: { type: 'DATE' },
            identifier: { type: "enum('int', '12.50', '0042', '1E-309')" },
            rate: { type: 'NUMERIC(18, 2)' },
          },
        },
      });
    }
    const turn = toTurnResponse(makeTurn({
      semantic_query: { measures: ['amount'], dimensions: ['identifier', 'posted', 'rate', 'constructor'] },
      query_result_sample: [record],
      query_result_rows: rowCount,
      result_meta: refetch ? meta : { ...meta, column_types: { posted: 'DATE', identifier: 'varchar', rate: 'NUMBER' } },
    }));
    const resolved = await resolveFullResult(turn, DEFAULT_OPTS);
    if (resolved.status !== 'ok') throw new Error(`Unexpected resolution: ${resolved.status}`);
    expect(mockExecuteQuery).toHaveBeenCalledTimes(refetch ? 1 : 0);

    const { headers, rows, columnTypes } = resolved;
    const expected = refetch
      ? [[45292, '12.50', 12.5, 7, false], [45293, '0042', '123456789012345.6', 8, ''], [45293, '1E-309', '1E-309', 9, '']]
      : [['12.50', 45292, 12.5, 7, false]];
    const formats = refetch
      ? ['yyyy-mm-dd', '@', null, null, null, 'yyyy-mm-dd', '@', '@', null, null, 'yyyy-mm-dd', '@', '@', null, null]
      : ['@', 'yyyy-mm-dd', null, null, null];
    for (const target of ['worksheet', 'pivot'] as const) {
      const excel = installExcelShim(['Sheet1']);
      Object.assign(excel.workbook, { functions: { date: () => ({ load() {}, value: 36526 }) } });
      try {
        const { result } = renderHook(() => useExcel());
        if (target === 'worksheet') {
          await result.current.insertTable(headers, rows, { useActiveCell: true }, { columnTypes });
        } else {
          await result.current.insertLocalPivot(headers, rows, {
            rowFields: ['posted', 'identifier', 'rate'], dataFields: ['amount'], columnFields: [], filterFields: [],
          }, undefined, columnTypes);
        }
        expect(excel.workbook.allTables().map(table => table.bodyRows)).toEqual([expected]);
        expect(excel.workbook.ops('range.numberFormat')[0]?.detail).toEqual({
          sheet: target === 'worksheet' ? 'Sheet1' : 'Pivot Data',
          address: 'A1', formats: [...headers.map(() => '@'), ...formats],
        });
      } finally {
        excel.restore();
      }
    }
  },
);

it('gives calculated columns of a complete answer as numbers and keeps text and exact members as text', async () => {
  const turn = toTurnResponse(makeTurn({
    citations: [
      { kind: 'dimension', name: 'account_type', display_name: 'Account Type' },
      { kind: 'measure', name: 'base_amount', display_name: 'Base Amount' },
    ] as TurnResponse['citations'],
    query_result_sample: [
      { account_type: '0042', member_key: '123456789012345.6', base_amount: '36002880.16',
        share_percent: '19.88438144266089490200', code_text: '0042', last_id: '12345678901234567890' },
      { account_type: '0073', member_key: '7.5', base_amount: '35860530.51',
        share_percent: '19.80576176761683938600', code_text: '19.5', last_id: '12' },
    ],
    query_result_rows: 2,
    result_meta: {
      ...completePreview, rows_returned: 2, total_rows: 2, total_rows_lower_bound: 2,
      column_types: { account_type: 'character varying', member_key: 'numeric' },
      decimal_columns: ['member_key', 'base_amount', 'share_percent', 'last_id'],
    },
  }));

  expect(await resolveFullResult(turn, DEFAULT_OPTS)).toMatchObject({
    status: 'ok',
    headers: ['account_type', 'member_key', 'base_amount', 'share_percent', 'code_text', 'last_id'],
    rows: [
      ['0042', '123456789012345.6', 36002880.16, 19.884381442660895, '0042', '12345678901234567890'],
      ['0073', '7.5', 35860530.51, 19.80576176761684, '19.5', 12],
    ],
  });
});

describe('Round 8 real Insert Table resolution', () => {
  it.each([false, undefined])('blocks a complete 60-row calculated result without losing profit (marker %s)', async (replayable) => {
    const sample = Array.from({ length: 50 }, (_, index) => ({ country: String(index), revenue: 100, cost: 60, profit: 40 }));
    const result = await resolveFullResult(makeTurn({
      query_result_sample: sample, query_result_rows: 60,
      semantic_query: { measures: ['revenue', 'cost'], dimensions: ['country'], limit: 100, replayable },
    }), DEFAULT_OPTS);
    expect(result.status).toBe('blocked');
    expect(mockExecuteQuery).not.toHaveBeenCalled();
    expect(showToast).toHaveBeenCalledWith(strings.toasts.insertReplayUnsupported, 'warning');
  });

  it('refetches a supported 60-row result with every value and column intact', async () => {
    const data = Array.from({ length: 60 }, (_, index) => ({ region: String(index), amount: index * 7 }));
    mockExecuteQuery.mockResolvedValueOnce({ data });
    const result = await resolveFullResult(makeTurn({
      query_result_sample: data.slice(0, 50), query_result_rows: 60,
    }), DEFAULT_OPTS);
    expect(result).toMatchObject({ status: 'ok', headers: ['region', 'amount'], rows: data.map(row => [row.region, row.amount]) });
  });
});

// ---------------------------------------------------------------------------
// TESTS
// ---------------------------------------------------------------------------

describe('resolveFullResult discriminated result', () => {
  // ---- status: empty ----

  it('returns {status:"empty"} when sample is null', async () => {
    const turn = makeTurn({ query_result_sample: null });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({ status: 'empty' });
    expect(showToast).not.toHaveBeenCalled();
  });

  it('returns {status:"empty"} when sample is an empty array', async () => {
    const turn = makeTurn({ query_result_sample: [] });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({ status: 'empty' });
    expect(showToast).not.toHaveBeenCalled();
  });

  it('uses the executed persona and predicates for a complete preview after a pane change', async () => {
    const filters = [{ dimension: 'status', operator: 'eq', value: 'completed' }];
    const turn = makeTurn({ query_result_sample: SAMPLE_3_ROWS, query_result_rows: 3,
      result_meta: { version: 1, result_id: 'sample', completeness: 'complete', overflow: false, reasons: [],
        rows_returned: 3, effective_row_limit: 100, limit_source: 'system_default',
        user_requested_limit: null, total_rows: 3, total_rows_lower_bound: 3,
        drill_scope: { model_id: 'm1', deployed_version_id: 'A1', fact_group_id: null, persona_id: 'west', filters } },
    });
    expect(await resolveFullResult(turn, { ...DEFAULT_OPTS, activePersonaId: 'east' })).toMatchObject({
      wasRefetched: false, drillScope: { personaId: 'west', drillExecution: { persona: 'west', filters } },
    });
    expect(mockExecuteQuery).not.toHaveBeenCalled();
  });

  // ---- status: ok (not truncated) ----

  it('returns {status:"ok"} with headers and rows when sample is not truncated', async () => {
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 3,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({
      status: 'ok',
      wasRefetched: false,
      resultMeta: null,
      headers: ['region', 'amount'],
      rows: [['US', 100], ['UK', 200], ['DE', 300]],
      drillScope: { deployedVersionId: undefined, factGroupId: undefined, personaId: undefined },
      drillCoordinates: { columns: [{ key: 'region' }, { key: 'amount' }], rows: SAMPLE_3_ROWS },
    });
    expect(showToast).not.toHaveBeenCalled();
    expect(mockExecuteQuery).not.toHaveBeenCalled();
  });

  it.each([['the saved preview', 1], ['a new extract', 2]])('Bug-19554: %s is written in the order of the answer', async (_, total) => {
    // The database returns the keys of a saved row in its own order.
    const saved = [{ amount: 100, region: 'US' }];
    if (total === 2) mockExecuteQuery.mockResolvedValueOnce({ data: [...saved, { amount: 200, region: 'UK' }], query: {} });
    const result = await resolveFullResult(makeTurn({
      query_result_sample: saved, query_result_rows: total as number,
      result_meta: { ...completePreview, rows_returned: total as number, result_columns: ['region', 'amount'] },
    }), DEFAULT_OPTS);
    expect(result).toMatchObject({
      status: 'ok', wasRefetched: total === 2, headers: ['region', 'amount'],
      rows: total === 2 ? [['US', 100], ['UK', 200]] : [['US', 100]],
      drillCoordinates: { columns: [{ key: 'region' }, { key: 'amount' }] },
    });
  });

  it('returns {status:"ok"} when query_result_rows is null (assumes not truncated)', async () => {
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: null,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result.status).toBe('ok');
    expect(mockExecuteQuery).not.toHaveBeenCalled();
  });

  // ---- status: blocked (truncated, cannot re-fetch) ----

  it('returns {status:"blocked"} with warning toast when truncated but no semantic_query', async () => {
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
      semantic_query: null,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      templates.toasts.insertTruncatedWarning(3, 500),
      'warning',
    );
  });

  it('returns {status:"blocked"} with warning toast when truncated but no projectId', async () => {
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const result = await resolveFullResult(turn, { projectId: null, modelId: 'm1', activePersonaId: null });
    expect(result).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
  });

  it('returns {status:"blocked"} with warning toast when truncated but no modelId', async () => {
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const result = await resolveFullResult(turn, { projectId: 'p1', modelId: null, activePersonaId: null });
    expect(result).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
  });

  // ---- status: blocked (truncated, re-fetch fails) ----

  it('returns {status:"blocked"} with refetch-failed toast when re-fetch throws', async () => {
    mockExecuteQuery.mockRejectedValueOnce(new Error('Network error'));
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      templates.toasts.insertRefetchFailed(3, 500),
      'warning',
    );
  });

  // ---- Bug-6357-B: status: blocked (truncated, re-fetch returns empty) ----

  it('returns {status:"blocked"} when re-fetch succeeds but returns empty data (Bug-6357-B)', async () => {
    mockExecuteQuery.mockResolvedValueOnce({ data: [] });
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      templates.toasts.insertRefetchEmpty(3, 500),
      'warning',
    );
  });

  it('returns {status:"blocked"} when re-fetch succeeds but data is null (Bug-6357-B)', async () => {
    mockExecuteQuery.mockResolvedValueOnce({ data: null });
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      templates.toasts.insertRefetchEmpty(3, 500),
      'warning',
    );
  });

  // ---- status: ok (truncated, re-fetch succeeds with data) ----

  it('returns {status:"ok"} with full data when re-fetch succeeds', async () => {
    const fullData = [
      { region: 'US', amount: 100 },
      { region: 'UK', amount: 200 },
      { region: 'DE', amount: 300 },
      { region: 'FR', amount: 400 },
      { region: 'JP', amount: 500 },
    ];
    mockExecuteQuery.mockResolvedValueOnce({
      data: fullData, query: { deployed_version_id: 'A1', fact_group_id: 'sales', persona_id: 'west' },
    });
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 5,
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result).toEqual({
      status: 'ok',
      wasRefetched: true,
      resultMeta: expect.anything(),
      headers: ['region', 'amount'],
      rows: [['US', 100], ['UK', 200], ['DE', 300], ['FR', 400], ['JP', 500]],
      drillScope: { deployedVersionId: 'A1', factGroupId: 'sales', personaId: 'west' },
      drillCoordinates: { columns: [{ key: 'region' }, { key: 'amount' }], rows: fullData },
    });
    expect(showToast).not.toHaveBeenCalled();
  });

  // ---- Bug-7392: re-fetch preserves agent-schema filters ----

  it('Bug-7392/Bug-10171: re-fetch preserves filters/order and removes only the Agent default cap', async () => {
    const fullData = [{ region: 'EMEA', amount: 50000 }];
    mockExecuteQuery.mockResolvedValueOnce({ data: fullData });
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 100,
      result_meta: {
        version: 1, result_id: 'known-system-cap', completeness: 'partial',
        overflow: true, reasons: ['query_row_limit'], rows_returned: 50,
        effective_row_limit: 50, limit_source: 'system_default',
        user_requested_limit: null, total_rows: null, total_rows_lower_bound: 51,
      },
      // Agent-service schema: where/having/sort, NOT filters/order
      semantic_query: {
        model_id: 'model-uuid',
        measures: ['amount'],
        dimensions: ['region'],
        where: [
          { name: 'region', op: 'eq', value: 'EMEA' },
          { name: 'year', op: 'gte', value: 2024 },
        ],
        sort: [
          { name: 'amount', direction: 'desc' },
        ],
        limit: 50,
      },
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result.status).toBe('ok');

    // The critical assertion: executeQuery must receive the normalized
    // SemanticQuery with filters and order -- not an object where
    // filters/order are undefined (the pre-fix behavior that caused
    // unfiltered numbers to be inserted).
    expect(mockExecuteQuery).toHaveBeenCalledTimes(1);
    const [passedQuery] = mockExecuteQuery.mock.calls[0];
    expect(passedQuery.measures).toEqual(['amount']);
    expect(passedQuery.dimensions).toEqual(['region']);
    expect(passedQuery.filters).toEqual([
      { dimension: 'region', operator: 'eq', values: ['EMEA'] },
      { dimension: 'year', operator: 'gte', values: ['2024'] },
    ]);
    expect(passedQuery.order).toEqual({ amount: 'desc' });
    expect(passedQuery.limit).toBeUndefined();
    expect(passedQuery.limitIsUserRequested).toBe(false);
  });

  it('Bug-7392: re-fetch with plugin-schema filters passes them through unchanged', async () => {
    const fullData = [{ region: 'US', amount: 999 }];
    mockExecuteQuery.mockResolvedValueOnce({ data: fullData });
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 100,
      // Plugin schema: already has filters/order (e.g. from a Report Builder path)
      semantic_query: {
        measures: ['amount'],
        dimensions: ['region'],
        filters: [
          { dimension: 'region', operator: 'eq', values: ['US'] },
        ],
        order: { amount: 'desc' },
      },
    });
    const result = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(result.status).toBe('ok');

    const [passedQuery] = mockExecuteQuery.mock.calls[0];
    expect(passedQuery.filters).toEqual([
      { dimension: 'region', operator: 'eq', values: ['US'] },
    ]);
    expect(passedQuery.order).toEqual({ amount: 'desc' });
  });
});

// ---------------------------------------------------------------------------
// Bug-6357-A: insert handler toast behavior
// These simulate what handleInsertChart / handleInsertLocalPivot / handleInsertTable
// do with the discriminated result. The key invariant: when status === 'blocked',
// NO additional toast is shown (one was already shown by resolveFullResult).
// ---------------------------------------------------------------------------

describe('Bug-6357-A — insert handlers show exactly one correct toast', () => {
  /**
   * Simulates handleInsertChart logic from App.tsx.
   */
  function simulateInsertChart(resolved: ResolveResult): void {
    if (resolved.status === 'blocked') return;
    if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataToChart, 'info');
      return;
    }
    // status === 'ok' -- would insert chart, show success toast
    showToast(strings.toasts.chartCreated, 'success');
  }

  /**
   * Simulates handleInsertLocalPivot logic from App.tsx.
   */
  function simulateInsertPivot(resolved: ResolveResult): void {
    if (resolved.status === 'blocked') return;
    if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataForPivot, 'info');
      return;
    }
    showToast(strings.toasts.pivotCreated, 'success');
  }

  /**
   * Simulates handleInsertTable logic from App.tsx.
   */
  function simulateInsertTable(resolved: ResolveResult): void {
    if (resolved.status === 'blocked') return;
    if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataToInsert, 'info');
      return;
    }
    showToast('Inserted N rows', 'success');
  }

  // ---- Chart: truncation-blocked should NOT double-toast ----

  it('chart handler shows NO toast when result is blocked (toast already shown by resolveFullResult)', () => {
    simulateInsertChart({ status: 'blocked' });
    expect(showToast).not.toHaveBeenCalled();
  });

  it('chart handler shows "no data" toast when result is genuinely empty', () => {
    simulateInsertChart({ status: 'empty' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(strings.toasts.noDataToChart, 'info');
  });

  it('chart handler shows success toast on ok result', () => {
    simulateInsertChart({ status: 'ok', headers: ['a'], rows: [[1]] });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(strings.toasts.chartCreated, 'success');
  });

  // ---- Pivot: truncation-blocked should NOT double-toast ----

  it('pivot handler shows NO toast when result is blocked (toast already shown by resolveFullResult)', () => {
    simulateInsertPivot({ status: 'blocked' });
    expect(showToast).not.toHaveBeenCalled();
  });

  it('pivot handler shows "no data" toast when result is genuinely empty', () => {
    simulateInsertPivot({ status: 'empty' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(strings.toasts.noDataForPivot, 'info');
  });

  it('pivot handler shows success toast on ok result', () => {
    simulateInsertPivot({ status: 'ok', headers: ['a'], rows: [[1]] });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(strings.toasts.pivotCreated, 'success');
  });

  // ---- Table: truncation-blocked should NOT double-toast ----

  it('table handler shows NO toast when result is blocked', () => {
    simulateInsertTable({ status: 'blocked' });
    expect(showToast).not.toHaveBeenCalled();
  });

  it('table handler shows "no data" toast when result is genuinely empty', () => {
    simulateInsertTable({ status: 'empty' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(strings.toasts.noDataToInsert, 'info');
  });

  it('table handler shows success toast on ok result', () => {
    simulateInsertTable({ status: 'ok', headers: ['a'], rows: [[1]] });
    expect(showToast).toHaveBeenCalledTimes(1);
  });
});

// ---------------------------------------------------------------------------
// End-to-end: resolveFullResult -> handler shows exactly ONE toast total
// ---------------------------------------------------------------------------

describe('Bug-6357-A end-to-end: exactly one toast per truncation-blocked scenario', () => {
  it('chart: truncated + re-fetch fails -> ONE warning toast, NO "no data" toast', async () => {
    mockExecuteQuery.mockRejectedValueOnce(new Error('fail'));
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const resolved = await resolveFullResult(turn, DEFAULT_OPTS);
    // resolveFullResult showed one warning toast
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      templates.toasts.insertRefetchFailed(3, 500),
      'warning',
    );

    // Chart handler must NOT add a second toast
    showToast.mockClear();
    if (resolved.status === 'blocked') {
      // This is what the fixed handler does -- nothing
    } else if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataToChart, 'info');
    }
    expect(showToast).not.toHaveBeenCalled();
  });

  it('pivot: truncated + no semantic_query -> ONE warning toast, NO "no data" toast', async () => {
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
      semantic_query: null,
    });
    const resolved = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(showToast).toHaveBeenCalledTimes(1);

    showToast.mockClear();
    if (resolved.status === 'blocked') {
      // fixed handler: silent
    } else if (resolved.status === 'empty') {
      showToast(strings.toasts.noDataForPivot, 'info');
    }
    expect(showToast).not.toHaveBeenCalled();
  });

  it('Bug-6357-B e2e: truncated + re-fetch returns empty -> ONE warning toast, insert blocked', async () => {
    mockExecuteQuery.mockResolvedValueOnce({ data: [] });
    const turn = makeTurn({
      query_result_sample: SAMPLE_3_ROWS,
      query_result_rows: 500,
    });
    const resolved = await resolveFullResult(turn, DEFAULT_OPTS);
    expect(resolved).toEqual({ status: 'blocked' });
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      templates.toasts.insertRefetchEmpty(3, 500),
      'warning',
    );
  });
});

describe('current selected-group extraction', () => {
  it('re-extracts even a complete historical preview under the requested current scope', async () => {
    mockExecuteQuery.mockResolvedValueOnce({data:[{region:'US',amount:7}],has_more:false});
    const result = await resolveFullResult(makeTurn({query_result_sample:SAMPLE_3_ROWS,query_result_rows:3,
      result_meta:completePreview}), {...DEFAULT_OPTS,activePersonaId:'persona',scope:{factGroupId:'g1'}});
    expect(mockExecuteQuery).toHaveBeenCalledWith(expect.anything(),expect.objectContaining({
      modelId:'m1',personaId:'persona',factGroupId:'g1'}));
    expect(result).toMatchObject({status:'ok',rows:[['US',7]]});
  });

  it('Bug-11139: a complete preview with no group or per-model choice is inserted without a second query', async () => {
    const result = await resolveFullResult(makeTurn({query_result_sample:SAMPLE_3_ROWS,query_result_rows:3,
      result_meta:completePreview}),
      {...DEFAULT_OPTS,activePersonaId:'persona',scope:{factGroupId:null,deployedVersionId:'v1',principalKey:'u'}});
    expect(mockExecuteQuery).not.toHaveBeenCalled();
    expect(result).toMatchObject({status:'ok',wasRefetched:false,rows:[['US',100],['UK',200],['DE',300]]});
  });

  it('Bug-11139: a complete recipe answer with no group chosen is inserted from its preview', async () => {
    const result = await resolveFullResult(makeTurn({query_result_sample:SAMPLE_3_ROWS,query_result_rows:3,
      semantic_query:{tool:'run_recipe'},result_meta:completePreview}),
      {...DEFAULT_OPTS,scope:{factGroupId:null,deployedVersionId:'v1',principalKey:'u'}});
    expect(result).toMatchObject({status:'ok',wasRefetched:false});
    expect(showToast).not.toHaveBeenCalled();
  });

  it('Bug-11139: a complete recipe answer under a chosen group is refused as not reproducible, not as truncated', async () => {
    const result = await resolveFullResult(makeTurn({query_result_sample:SAMPLE_3_ROWS,query_result_rows:3,
      semantic_query:{tool:'run_recipe'},result_meta:completePreview}),
      {...DEFAULT_OPTS,scope:{factGroupId:'g1'}});
    expect(result).toEqual({status:'blocked'});
    expect(mockExecuteQuery).not.toHaveBeenCalled();
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(strings.toasts.insertReplayUnsupported,'warning');
  });

  it('discards a result after the group changes and never falls back to historical data', async () => {
    let current = true;
    mockExecuteQuery.mockImplementationOnce(async () => {current = false; return {data:SAMPLE_3_ROWS};});
    const result = await resolveFullResult(makeTurn({query_result_sample:SAMPLE_3_ROWS,query_result_rows:3,
      result_meta:completePreview}), {...DEFAULT_OPTS,scope:{factGroupId:'g1'},isCurrent:()=>current});
    expect(result).toEqual({status:'blocked'});
  });

  it('refuses an original foreign-model extract instead of applying the home group to it', async () => {
    const result = await resolveFullResult(makeTurn({query_result_sample:SAMPLE_3_ROWS,query_result_rows:3,
      semantic_query:{model_id:'foreign',measures:['amount'],dimensions:['region']}}),
      {...DEFAULT_OPTS,scope:{factGroupId:'g1'}});
    expect(result).toEqual({status:'blocked'});
    expect(mockExecuteQuery).not.toHaveBeenCalled();
  });
});
