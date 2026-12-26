/**
 * Bug-10302 (wiring): "Insert Table" on an Agent answer must write the drill
 * maps onto the table it inserts.
 *
 * The defect was one missing pair of arguments at this call site, so the guard
 * has to run the real `App.handleInsertTable` and inspect what reaches
 * `useExcel().insertTable` — a helper-level test of `buildTableDrillMetadata`
 * cannot see a caller that never passes its result on.
 *
 * Test escape: no test exercised the Agent insert-table path at App level.
 * Guard: this file. Tier: T1.
 */
import { createElement, type ReactNode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { TurnResponse } from '@tessallite/shared-ui';
import App from '../App';
import { configureApiClient } from '../api/client';
import { strings } from '../i18n/strings';
import { buildDrillRequestContext, resolveCellContext } from '../utils/cellContext';
import { installExcelShim } from '../../tests-harness/lib/excelShim';

const MEASURE_ID = 'e8d1d940-8e87-447e-952d-6e5f97165f0c';
const DIMENSION_ID = '6bb74b26-f1e3-451e-bc71-b4fe868de6ae';

vi.mock('@mui/icons-material', async () => ({
  Add: (await import('@mui/icons-material/Add')).default,
  AutoAwesomeOutlined: (await import('@mui/icons-material/AutoAwesomeOutlined')).default,
  History: (await import('@mui/icons-material/History')).default,
  DeleteOutline: (await import('@mui/icons-material/DeleteOutline')).default,
  AccountTreeOutlined: (await import('@mui/icons-material/AccountTreeOutlined')).default,
  BarChartOutlined: (await import('@mui/icons-material/BarChartOutlined')).default,
  FunctionsOutlined: (await import('@mui/icons-material/FunctionsOutlined')).default,
  ManageSearchOutlined: (await import('@mui/icons-material/ManageSearchOutlined')).default,
  OpenInNew: (await import('@mui/icons-material/OpenInNew')).default,
  PivotTableChartOutlined: (await import('@mui/icons-material/PivotTableChartOutlined')).default,
  TableChartOutlined: (await import('@mui/icons-material/TableChartOutlined')).default,
  InboxOutlined: (await import('@mui/icons-material/InboxOutlined')).default,
}));

const mocks = vi.hoisted(() => ({
  profile: { id: 'profile', name: 'P', serverUrl: 'https://server.example', tenantId: 't', email: 'e', createdAt: '' },
  insertTable: vi.fn(),
  useWorkbook: false,
  showToast: vi.fn(),
  applyTransition: vi.fn(),
  transitions: Promise.resolve() as Promise<unknown>,
  getCfHeartbeat: vi.fn(),
  executeQuery: vi.fn(),
  persistedModelContext: null as null | { projectId: string; modelId: string },
  persistedPersonaId: null as string | null,
  persistedDeployedVersionId: null as string | null,
  store: {
    startNewConversation: vi.fn(), resetSession: vi.fn(),
    setPendingPersonaId: vi.fn(), setActiveConversation: vi.fn(),
    activeConversationId: null,
  },
  turn: {
    id: 'turn-10302', conversation_id: 'conv-1', turn_index: 0,
    user_message: 'base amount by city', answer_text: 'Base amount by city',
    status: 'complete', latency_ms: null, thought_summary: null,
    semantic_query: { measures: ['base_amount'], dimensions: ['city_name'] } as TurnResponse['semantic_query'],
    routed_sql: null, route: null,
    citations: [
      { kind: 'measure', id: 'e8d1d940-8e87-447e-952d-6e5f97165f0c', name: 'base_amount', display_name: 'city_name', value: null, definition: null, route_type: null, filter_grain: null },
      { kind: 'dimension', id: '6bb74b26-f1e3-451e-bc71-b4fe868de6ae', name: 'city_name', display_name: 'base_amount', value: null, definition: null, route_type: null, filter_grain: null },
    ],
    user_feedback: null, judge_verdict: null, judge_reasoning: null,
    judge_metrics: null, guardrail_actions: null,
    usage_input_tokens: null, usage_output_tokens: null,
    rendered_output: null, llm_plan: null, query_result_rows: 2,
    result_meta: {
      drill_scope: { model_id: "m1", deployed_version_id: "original", persona_id: "west", fact_group_id: null, filters: [{ dimension: "status", operator: "in", value: ["completed"] }] },
      version: 1, result_id: 'result-10302', completeness: 'complete',
      overflow: false, reasons: [], rows_returned: 2, effective_row_limit: 1000,
      limit_source: 'system_default', user_requested_limit: null,
      total_rows: 2, total_rows_lower_bound: 2,
      column_roles: { city_name: 'dimension', base_amount: 'measure' },
      decimal_columns: ['base_amount'],
    },
    query_result_sample: [
      { city_name: 'Paris', base_amount: '22951862.47' },
      { city_name: 'Cairo', base_amount: '22381938.16' },
    ] as Array<{ city_name: string | null; base_amount: string }>,
    calculation_steps: null, chart_type: null, provider: null, judge_pending: undefined,
  } satisfies TurnResponse,
}));

vi.mock('@tessallite/shared-ui', () => ({
  parseVisualArtifact: () => null,
  useConversationStore: (select: (state: unknown) => unknown) => select(mocks.store),
  ChatProvider: ({ children }: { children: ReactNode }) => children,
  ChatCanvas: (props: {
    renderTurnActions: (turn: TurnResponse, rows: Record<string, unknown>[]) => ReactNode;
    [key: string]: unknown;
  }) => props.renderTurnActions(mocks.turn, mocks.turn.query_result_sample),
}));
vi.mock('../hooks/useAuth', () => ({
  useAuth: () => ({ authState: 'authenticated', profiles: [], activeProfile: mocks.profile }),
}));
vi.mock('../api/auth', () => ({ getCurrentUser: async () => ({ id: 'user-1' }) }));
vi.mock('../hooks/useExcel', async importOriginal => {
  const actual = await importOriginal<typeof import('../hooks/useExcel')>();
  return {
    ...actual,
    useExcel: (...args: Parameters<typeof actual.useExcel>) => {
      const excel = actual.useExcel(...args);
      return mocks.useWorkbook ? excel : { ...excel, insertTable: mocks.insertTable };
    },
  };
});
vi.mock('../hooks/usePersona', () => ({
  usePersonaFiltered: () => ({ personas: [], activePersona: null }),
}));
vi.mock('../hooks/useModel', () => ({
  useGlossary: () => ({ data: [] }),
  useModel: (_projectId: string | null, modelId: string | null) => ({
    data: modelId ? { id: modelId, deployed_version_id: 'v1' } : undefined,
    isLoading: false,
  }),
  useFactGroups: () => ({ data: [], isLoading: false }),
}));
vi.mock('../api/gateway', () => ({ healthCheck: async () => undefined }));
vi.mock('../api/modelService', () => ({
  getProjects: async () => [{ id: 'p1', name: 'Project' }],
  getModels: async () => [{ id: 'm1', name: 'Model', slug: 'model' }],
}));
vi.mock('../api/agentService', () => ({ getAgentConfig: async () => ({ enabled: true }) }));
vi.mock('../api/agentChatAdapter', () => ({
  createExcelAdapter: () => ({ getConversations: async () => [] }),
}));
vi.mock('../api/queryRouter', () => ({ executeQuery: (...args: unknown[]) => mocks.executeQuery(...args) }));
vi.mock('../utils/workbookMetadata', async importOriginal => ({
  ...await importOriginal<typeof import('../utils/workbookMetadata')>(),
  // The workbook has its saved identity; its scope is the storage record below.
  getWorkbookId: async () => 'wb-test',
}));
vi.mock('../utils/storage', async importOriginal => {
  // The workbook's saved scope and the shared context are one record here.
  const saved = () => ({
    profile: mocks.profile, modelContext: mocks.persistedModelContext, personaId: mocks.persistedPersonaId,
    factGroupId: null, deployedVersionId: mocks.persistedDeployedVersionId,
  });
  return {
    ...await importOriginal<typeof import('../utils/storage')>(),
    getLastMode: async () => 'ask', setLastMode: async () => undefined,
    getWorkbookScope: async () => saved(),
    getScopeWorkbookId: async () => null,
    getFunctionRuntimeContext: async () => saved(),
    publishWorkbookScope: async (_workbookId: string | null, scope: {
      modelContext: { projectId: string; modelId: string } | null; personaId: string | null; deployedVersionId?: string | null;
    }) => {
      const model = scope.modelContext;
      mocks.persistedModelContext = model ? { projectId: model.projectId, modelId: model.modelId } : null;
      mocks.persistedPersonaId = scope.personaId;
      mocks.persistedDeployedVersionId = scope.deployedVersionId ?? null;
    },
    getCfHeartbeat: (...args: unknown[]) => mocks.getCfHeartbeat(...args),
    isCfHeartbeatCurrent: (heartbeat: number | null, startedAt: number) => (
      heartbeat !== null && Number.isFinite(heartbeat) && heartbeat >= startedAt
    ),
  };
});
vi.mock('../functions', () => ({
  clearFunctionCaches: vi.fn(),
  applyContextTransition: (options: unknown) => mocks.applyTransition(options),
}));
vi.mock('../components/Toast/ToastProvider', () => ({
  ToastProvider: ({ children }: { children: ReactNode }) => children,
  ToastViewport: () => null,
  useToast: () => ({ showToast: mocks.showToast, resolveToast: vi.fn() }),
}));
vi.mock('../components/Confirm/ConfirmProvider', () => ({
  ConfirmProvider: ({ children }: { children: ReactNode }) => children,
  useConfirm: () => vi.fn(),
}));
vi.mock('../components/LoginScreen/LoginScreen', () => ({ default: () => null }));
vi.mock('../components/ReportBuilder/ReportBuilder', () => ({ default: () => null }));
vi.mock('../components/KpiPanel', () => ({ KpiPanel: () => null }));
vi.mock('../components/Glossary/GlossaryModal', () => ({ default: () => null }));
vi.mock('../components/DrillThrough/DrillPanel', () => ({ default: () => null }));
vi.mock('../components/Settings/DiagnosticsPanel', () => ({ default: () => null }));
vi.mock('../components/Shell', () => ({
  AppHeader: () => null, ModeTabs: () => null, OfflineBanner: () => null,
  FunctionsUnboundBanner: () => null, AppFooter: () => null,
}));

beforeEach(() => {
  vi.clearAllMocks();
  configureApiClient(mocks.profile.serverUrl, undefined, 'jwt');
  // One queue, as in the functions runtime: transitions run in order and a
  // superseded one writes nothing.
  mocks.transitions = Promise.resolve();
  mocks.applyTransition.mockImplementation(({ isCurrent, persist }: {
    isCurrent?: () => boolean; persist?: () => Promise<void>;
  }) => {
    const transition = mocks.transitions.then(async () => {
      if (isCurrent && !isCurrent()) return;
      await persist?.();
    });
    mocks.transitions = transition.catch(() => undefined);
    return transition;
  });
  mocks.getCfHeartbeat.mockImplementation(() => null);
  mocks.persistedModelContext = null;
  mocks.persistedPersonaId = null;
  mocks.persistedDeployedVersionId = null;
  mocks.turn.semantic_query = { measures: ['base_amount'], dimensions: ['city_name'] };
  mocks.executeQuery.mockResolvedValue({ data: mocks.turn.query_result_sample, result_meta: mocks.turn.result_meta });
  mocks.insertTable.mockResolvedValue({ address: 'Sheet1!A1:B3', postStepWarning: false });
});
afterEach(async () => {
  cleanup();
  // A write the unmounted pane had already started must land before the next
  // case resets the saved scope, not inside it.
  let drained: Promise<unknown> | null = null;
  while (drained !== mocks.transitions) {
    drained = mocks.transitions;
    await drained;
  }
  mocks.useWorkbook = false;
  vi.restoreAllMocks();
});

async function flushAppEffects(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  });
}

describe('Bug-10302: Agent "Insert Table" writes the drill maps', () => {
  it.each(['run_recipe', 'compound_query'])('inserts a complete %s preview without another query', async tool => {
    // Bug-11139: run the App caller, which always supplies a scope object.
    mocks.turn.semantic_query = { tool };
    render(createElement(App));
    await waitFor(() => expect(mocks.persistedDeployedVersionId).toBe('v1'));
    await flushAppEffects();
    const button = (await screen.findAllByLabelText(strings.insertActions.insertTable)).find(b => b.tagName === 'BUTTON');
    expect(button).toBeDefined();
    await act(async () => { fireEvent.click(button!); });
    await waitFor(() => expect(mocks.insertTable).toHaveBeenCalledOnce());
    expect(mocks.insertTable.mock.calls[0].slice(0, 2)).toEqual([
      ['city_name', 'base_amount'], [['Paris', 22951862.47], ['Cairo', 22381938.16]],
    ]);
    expect(mocks.executeQuery).not.toHaveBeenCalled();
  });

  it('passes measureColumns, dimensionColumns and formats keyed by the inserted headers', async () => {
    const meta = mocks.turn.result_meta;
    // Bug-19599: the answer's own formats and currency reach the worksheet.
    mocks.turn.result_meta = {
      ...meta, currency_columns: { base_amount: 'EUR' },
      annotation: { measures: { base_amount: { format: 'currency' } } },
    } as typeof meta;
    render(createElement(App));
    await waitFor(() => expect(mocks.persistedDeployedVersionId).toBe('v1'));
    await flushAppEffects();
    const buttons = await screen.findAllByLabelText(strings.insertActions.insertTable);
    const button = buttons.find(b => b.tagName === 'BUTTON');
    expect(button).toBeDefined();
    await act(async () => { fireEvent.click(button!); });
    await waitFor(() => expect(mocks.insertTable).toHaveBeenCalled());

    const [headers, , , metadata] = mocks.insertTable.mock.calls[0] as [
      string[], unknown, unknown, Record<string, unknown>,
    ];
    mocks.turn.result_meta = meta;
    expect(headers).toEqual(['city_name', 'base_amount']);
    expect(metadata).toMatchObject({ formatTokens: { base_amount: 'currency' }, currency: 'EUR' });
    // Every inserted header must resolve, or drill-through cannot start.
    const measureColumns = metadata.measureColumns as Record<string, string>;
    const dimensionColumns = metadata.dimensionColumns as Record<string, string>;
    expect(measureColumns.base_amount).toBe(MEASURE_ID);
    expect(dimensionColumns.city_name).toBe('city_name');
    expect(metadata.columnHeaders).toEqual(headers);
    expect(metadata.drillCoordinates).toEqual({
      rows: mocks.turn.query_result_sample,
      columns: [{ key: 'city_name', role: 'dimension' }, { key: 'base_amount', role: 'measure' }],
    });
    // The dimension id is not a drill mapping target: drill filters name the
    // dimension by its semantic name, not its UUID.
    expect(Object.values(dimensionColumns)).not.toContain(DIMENSION_ID);
  });
  // Guards Bug-16770 and the worksheet drill coordinates of Bug-16008 and Bug-16116.
  it.each(['complete preview', 're-executed result'])('writes the original measures beside typed members from a %s', async source => {
    const shim = installExcelShim(['Sheet1']);
    const originalSample = mocks.turn.query_result_sample;
    const originalCount = mocks.turn.query_result_rows;
    const records = [
      { city_name: null, base_amount: '41.25' },
      { city_name: '', base_amount: '0' },
      { city_name: '(null)', base_amount: '-3' },
      { city_name: '0042', base_amount: '7' },
    ];
    const reexecuted = source === 're-executed result';
    const measureId = reexecuted ? '17cdae4a-6794-4a2e-9325-daaa6ea8a737' : MEASURE_ID;
    mocks.useWorkbook = true;
    mocks.turn.query_result_sample = reexecuted ? records.slice(0, 1) : records;
    mocks.turn.query_result_rows = records.length;
    if (reexecuted) {
      const { column_roles: _previewRoles, ...extractionMeta } = mocks.turn.result_meta;
      mocks.executeQuery.mockResolvedValueOnce({
        query: { deployed_version_id: "replayed", persona_id: "east", fact_group_id: "sales", filters: [{ dimension: "status", operator: "in", values: ["paid"] }] },
        // A replay can return the same fields in a different order, with typed measures.
        data: records.map(({ city_name, base_amount }) => ({ base_amount: Number(base_amount), city_name })),
        annotation: {
          dimensions: { city_name: { title: 'base_amount', type: 'text' } },
          measures: { base_amount: { title: 'city_name', type: 'sum', id: measureId } },
        },
        result_meta: extractionMeta,
      });
    }
    try {
      render(createElement(App));
      await waitFor(() => expect(mocks.persistedDeployedVersionId).toBe('v1'));
      await flushAppEffects();
      const button = (await screen.findAllByLabelText(strings.insertActions.insertTable)).find(b => b.tagName === 'BUTTON');
      await act(async () => { fireEvent.click(button!); });
      expect(mocks.executeQuery).toHaveBeenCalledTimes(reexecuted ? 1 : 0);

      const measureColumn = reexecuted ? 0 : 1;
      const dimensionColumn = reexecuted ? 1 : 0;
      const sheet = shim.workbook.sheet('Sheet1')!;
      expect(records.map((_, index) => sheet.getCell(index + 1, measureColumn))).toEqual([41.25, 0, -3, 7]);
      expect(sheet.getCell(4, dimensionColumn)).toBe('0042');
      for (const [index, row] of records.entries()) {
        const cell = `Sheet1!${reexecuted ? 'A' : 'B'}${index + 2}`;
        const context = await resolveCellContext(cell, Number(row.base_amount), '');
        expect(context).toMatchObject({
          measureId,
          deployedVersionId: reexecuted ? 'replayed' : 'original',
          personaId: reexecuted ? 'east' : 'west',
          factGroupId: reexecuted ? 'sales' : undefined,
          drillFilters: [{ column: 'city_name', op: row.city_name === null ? 'is_null' : 'eq', value: row.city_name }],
        });
        expect(context.unavailableReason).toBeUndefined();
        expect(buildDrillRequestContext(context, 'east')).toMatchObject({
          persona_id: reexecuted ? 'east' : 'west',
          filters: [{ column: 'status', op: 'in', value: [reexecuted ? 'paid' : 'completed'] }],
        });
      }
    } finally {
      mocks.turn.query_result_sample = originalSample;
      mocks.turn.query_result_rows = originalCount;
      shim.restore();
    }
  });

  it('keeps a measure-only answer drillable with its original filters and no row grouping', async () => {
    const shim = installExcelShim(['Sheet1']);
    const original = { sample: mocks.turn.query_result_sample, rows: mocks.turn.query_result_rows, meta: mocks.turn.result_meta };
    mocks.useWorkbook = true;
    mocks.turn.semantic_query = { measures: ['base_amount'], dimensions: [] };
    mocks.turn.query_result_sample = [{ base_amount: '100' }] as typeof original.sample;
    mocks.turn.query_result_rows = 1;
    mocks.turn.result_meta = { ...original.meta, rows_returned: 1, total_rows: 1, total_rows_lower_bound: 1,
      column_roles: { base_amount: 'measure' } } as typeof original.meta;
    try {
      render(createElement(App));
      await waitFor(() => expect(mocks.persistedDeployedVersionId).toBe('v1'));
      await flushAppEffects();
      const button = (await screen.findAllByLabelText(strings.insertActions.insertTable)).find(b => b.tagName === 'BUTTON');
      await act(async () => { fireEvent.click(button!); });

      const context = await resolveCellContext('Sheet1!A2', 100, '');
      expect(context).toMatchObject({ measureId: MEASURE_ID, personaId: 'west' });
      expect(context.unavailableReason).toBeUndefined();
      expect(buildDrillRequestContext(context, 'east')).toMatchObject({
        persona_id: 'west', grouping_levels: [],
        filters: [{ column: 'status', op: 'in', value: ['completed'] }],
      });
    } finally {
      mocks.turn.query_result_sample = original.sample;
      mocks.turn.query_result_rows = original.rows;
      mocks.turn.result_meta = original.meta;
      shim.restore();
    }
  });
});
