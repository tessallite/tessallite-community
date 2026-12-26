import { createElement, type ReactNode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ResultMeta, TurnResponse, VisualArtifact } from '@tessallite/shared-ui';
import * as catalogue from '../api/modelService';
import { markOfficeReady } from '../utils/officeReady';
import App from '../App';
import { configureApiClient, getApiClientSession } from '../api/client';
import * as cellContext from '../utils/cellContext';
import * as charts from '../utils/excelCharts';
import {
  FORMULA_ATTEMPT_EVENT,
  FORMULA_BINDING_PROBE_TIMEOUT_MS,
} from '../utils/formulaBindingProbe';
import { strings, templates } from '../i18n/strings';
import { recordNativeConnection, withdrawNativeConnection } from '../utils/nativeConnection';
import type { ConnectionProfile } from '../utils/storage';
import { installExcelShim } from '../../tests-harness/lib/excelShim';

// Load the real icons used by this path without evaluating the entire icon catalogue.
vi.mock('@mui/icons-material', async () => ({
  ExpandMore: (await import('@mui/icons-material/ExpandMore')).default,
  FilterAltOutlined: (await import('@mui/icons-material/FilterAltOutlined')).default,
  MenuBookOutlined: (await import('@mui/icons-material/MenuBookOutlined')).default,
  Settings: (await import('@mui/icons-material/Settings')).default,
  PersonOutline: (await import('@mui/icons-material/PersonOutline')).default,
  Visibility: (await import('@mui/icons-material/Visibility')).default,
  VisibilityOff: (await import('@mui/icons-material/VisibilityOff')).default,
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


// Ask Tessallite uses the agent's chart choice and re-extracts the data when
// the saved answer only includes a sample.
const mocks = vi.hoisted(() => ({
  profile: { id: 'profile', name: 'P', serverUrl: 'https://server.example', tenantId: 't', email: 'e', createdAt: '' },
  grant: "",
  authState: "authenticated" as "authenticated" | "unauthenticated",
  applyTransition: vi.fn(),
  transitions: Promise.resolve() as Promise<unknown>,
  insertChart: vi.fn(),
  insertAgentChart: vi.fn(),
  insertLocalPivot: vi.fn(),
  readCellValue: vi.fn(),
  headerProps: null as null | Record<string, unknown>,
  drillPanelProps: null as null | { open: boolean; measureId: string },
  activeProfile: null as ConnectionProfile | null,
  getMeasures: vi.fn(),
  executeQuery: vi.fn(),
  getCfHeartbeat: vi.fn(),
  cfHeartbeat: null as number | null,
  persistedModelContext: null as null | { projectId: string; modelId: string },
  persistedPersonaId: null as string | null,
  persistedDeployedVersionId: null as string | null,
  persistModel: vi.fn(),
  showToast: vi.fn(),
  resolveToast: vi.fn(),
  chatCanvasProps: null as null | Record<string, unknown>,
  artifact: null as VisualArtifact | null,
  store: {
    startNewConversation: vi.fn(), resetSession: vi.fn(),
    setPendingPersonaId: vi.fn(), setActiveConversation: vi.fn(),
    activeConversationId: null,
  },
  turn: {
    id: 'turn-9737', conversation_id: 'conv-1', turn_index: 0,
    user_message: 'total base amount by account type this year',
    answer_text: 'Base amount by account type', status: 'complete',
    latency_ms: null, thought_summary: null,
    semantic_query: { measures: ['base_amount'], dimensions: ['account_type'] },
    routed_sql: null, route: null,
    citations: [
      { kind: 'measure', id: 'm1', name: 'base_amount', display_name: 'Base amount', value: null, definition: null, route_type: null, filter_grain: null },
      { kind: 'dimension', id: 'd1', name: 'account_type', display_name: 'Account type', value: null, definition: null, route_type: null, filter_grain: null },
    ],
    user_feedback: null, judge_verdict: null, judge_reasoning: null,
    judge_metrics: null, guardrail_actions: null,
    usage_input_tokens: null, usage_output_tokens: null,
    rendered_output: '{"kind":"tessallite.visual.v1"}', llm_plan: null, query_result_rows: 2,
    result_meta: {
      column_roles: undefined as ResultMeta['column_roles'],
      version: 1,
      result_id: 'result-9737',
      completeness: 'complete',
      overflow: false,
      reasons: [],
      rows_returned: 2,
      effective_row_limit: 1000,
      limit_source: 'system_default',
      user_requested_limit: null,
      total_rows: 2,
      total_rows_lower_bound: 2,
      decimal_columns: ['base_amount'],
    },
    query_result_sample: [
      { base_amount: '23332917.80', account_type: 'CREDIT' },
      { base_amount: '23055047.22', account_type: 'CURRENT' },
    ] as Record<string, unknown>[],
    calculation_steps: null, chart_type: 'pie', provider: null, judge_pending: undefined,
  } satisfies TurnResponse,
}));

// Keep the real App, ExcelChatShell, InsertActions and chart utilities. Isolate
// unrelated panels, remote services and the native Office boundary only.
vi.mock('@tessallite/shared-ui', () => ({
  parseVisualArtifact: () => mocks.artifact,
  useConversationStore: (select: (state: unknown) => unknown) => select(mocks.store),
  ChatProvider: ({ children }: { children: ReactNode }) => children,
  ChatCanvas: (props: {
    renderTurnActions: (turn: TurnResponse, rows: Record<string, unknown>[]) => ReactNode;
    [key: string]: unknown;
  }) => {
    mocks.chatCanvasProps = props;
    return props.renderTurnActions(mocks.turn, mocks.turn.query_result_sample);
  },
}));
vi.mock('../hooks/useAuth', async importOriginal => {
  const real = await importOriginal<typeof import('../hooks/useAuth')>();
  return { useAuth: () => mocks.grant ? real.useAuth() :
    ({ authState: mocks.authState, profiles: [], activeProfile: mocks.activeProfile }) };
});
vi.mock('../api/auth', async importOriginal => ({
  ...await importOriginal<typeof import('../api/auth')>(),
  getCurrentUser: async () => ({ id: 'user-1' }),
}));
vi.mock('../hooks/useExcel', () => ({
  useExcel: () => ({
    insertChart: mocks.insertChart,
    insertAgentChart: mocks.insertAgentChart,
    insertLocalPivot: mocks.insertLocalPivot,
    readCellValue: mocks.readCellValue,
  }),
}));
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
  getProjects: async () => [{ id: 'p1', name: 'Project', slug: 'project' }],
  getModels: async () => [{ id: 'm1', name: 'Model', slug: 'model' }],
  getMeasures: (...args: unknown[]) => mocks.getMeasures(...args),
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
    profile: mocks.activeProfile, modelContext: mocks.persistedModelContext, personaId: mocks.persistedPersonaId,
    factGroupId: null, deployedVersionId: mocks.persistedDeployedVersionId,
  });
  const actual = await importOriginal<typeof import('../utils/storage')>();
  return {
    ...actual,
    getLastMode: async () => 'ask', setLastMode: async () => undefined,
    getWorkbookScope: async () => saved(),
    getScopeWorkbookId: async () => null,
    getFunctionRuntimeContext: async () => ({ ...saved(), jwt: mocks.grant }),
    publishWorkbookScope: async (_workbookId: string | null, scope: {
      modelContext: { projectId: string; modelId: string } | null; personaId: string | null; deployedVersionId?: string | null;
    }, jwt: string) => {
      if (mocks.grant) mocks.activeProfile = (scope as typeof scope & { profile: typeof mocks.activeProfile }).profile;
      const model = scope.modelContext;
      if (!model) mocks.persistedModelContext = null;
      else if (model.projectId !== mocks.persistedModelContext?.projectId
        || model.modelId !== mocks.persistedModelContext?.modelId) await mocks.persistModel(model.projectId, model.modelId);
      mocks.persistedPersonaId = scope.personaId;
      mocks.persistedDeployedVersionId = scope.deployedVersionId ?? null;
      actual.restoreFunctionContext(jwt, saved());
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
  useToast: () => ({ showToast: mocks.showToast, resolveToast: mocks.resolveToast }),
}));
vi.mock('../components/Confirm/ConfirmProvider', () => ({
  ConfirmProvider: ({ children }: { children: ReactNode }) => children,
  useConfirm: () => vi.fn(),
}));
vi.mock('../components/ReportBuilder/ReportBuilder', () => ({ default: () => null }));
vi.mock('../components/KpiPanel', () => ({ KpiPanel: () => null }));
vi.mock('../components/Glossary/GlossaryModal', () => ({ default: () => null }));
vi.mock('../components/DrillThrough/DrillPanel', () => ({
  default: (props: { open: boolean; measureId: string }) => { mocks.drillPanelProps = props; return null; },
}));
vi.mock('../components/Settings/DiagnosticsPanel', () => ({ default: () => null }));
vi.mock('../components/Shell', async () => {
  const Header = (await import('../components/Shell/AppHeader')).default;
  return {
  AppHeader: (props: Parameters<typeof Header>[0]) => {
    mocks.headerProps = { ...props };
    return mocks.grant ? createElement(Header, props) : null;
  },
  ModeTabs: () => null, OfflineBanner: () => null,
  FunctionsUnboundBanner: () => createElement('div', { role: 'alert', 'data-testid': 'functions-unbound-banner' }),
  AppFooter: () => null,
  };
});

const headers = ['base_amount', 'account_type'];
const numericRows = [[23332917.8, 'CREDIT'], [23055047.22, 'CURRENT']];
// Bug-10302: the annotation carries each citation's entity id so an inserted
// table can be drilled; the pivot mapping consumes title/type and ignores it.
const annotation: charts.ChartAnnotation = {
  measures: { base_amount: { title: 'Base amount', type: 'measure', id: 'm1' } },
  dimensions: { account_type: { title: 'Account type', type: 'dimension', id: 'd1' } },
};

// The agent's artifact for this turn: pie over account_type / base_amount,
// shaped rows as the server ships them (strings). parseVisualArtifact carries
// the turn's declared decimal columns onto the artifact; only a declared
// decimal column turns returned text into a plotted number.
const pieArtifact = {
  kind: 'tessallite.visual.v1' as const, renderer: 'echarts' as const, chart_type: 'pie',
  columns: ['account_type', 'base_amount'],
  rows: [
    { account_type: 'CREDIT', base_amount: '23332917.80' },
    { account_type: 'CURRENT', base_amount: '23055047.22' },
  ],
  decimal_columns: ['base_amount'],
};

beforeEach(() => {
  vi.clearAllMocks();
  configureApiClient(mocks.profile.serverUrl, undefined, 'jwt');
  mocks.authState = "authenticated";
  mocks.activeProfile = mocks.profile;
  mocks.drillPanelProps = null;
  mocks.chatCanvasProps = null;
  mocks.headerProps = null;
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
  mocks.cfHeartbeat = null;
  mocks.persistedModelContext = null;
  mocks.persistedPersonaId = null;
  mocks.persistedDeployedVersionId = null;
  mocks.persistModel.mockImplementation(async (projectId: string, modelId: string) => {
    mocks.persistedModelContext = { projectId, modelId };
  });
  mocks.getCfHeartbeat.mockImplementation(() => mocks.cfHeartbeat);
  mocks.turn.query_result_rows = 2;
  mocks.turn.query_result_sample = [
    { base_amount: '23332917.80', account_type: 'CREDIT' },
    { base_amount: '23055047.22', account_type: 'CURRENT' },
  ];
  mocks.turn.semantic_query = { measures: ['base_amount'], dimensions: ['account_type'] };
  Object.assign(mocks.turn.result_meta, { annotation: undefined, currency_columns: undefined });
  mocks.turn.result_meta.column_roles = undefined;
  mocks.turn.result_meta.rows_returned = 2;
  mocks.turn.result_meta.total_rows = 2;
  mocks.turn.result_meta.total_rows_lower_bound = 2;
  mocks.executeQuery.mockResolvedValue({
    data: mocks.turn.query_result_sample,
    result_meta: mocks.turn.result_meta,
  });
  mocks.artifact = pieArtifact;
  mocks.insertChart.mockResolvedValue({ address: 'Chart Data!A1:B3' });
  mocks.insertAgentChart.mockResolvedValue({ address: 'Chart Data!A1:B3', postStepWarning: false });
  mocks.insertLocalPivot.mockResolvedValue(undefined);
  mocks.getMeasures.mockResolvedValue([
    { id: 'm1', name: 'base_amount', display_name: 'Base amount', default_agg: 'sum', measure_type: 'standard', is_additive: true },
  ]);
});
afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  mocks.grant = "";
  vi.useRealTimers();
  // A write the unmounted pane had already started must land before the next
  // case resets the saved scope, not inside it.
  let drained: Promise<unknown> | null = null;
  while (drained !== mocks.transitions) {
    drained = mocks.transitions;
    await drained;
  }
  vi.restoreAllMocks();
});

async function flushAppEffects(): Promise<void> {
  await act(async () => {
    // App startup chains health, mode, project, model, and agent-config
    // promises. Drain those continuations inside act so the binding tests do
    // not finish while unrelated App state updates are still pending.
    for (let i = 0; i < 12; i++) await Promise.resolve();
  });
}

async function renderReadyApp(): Promise<void> {
  render(createElement(App));
  await waitFor(() => expect(mocks.persistedDeployedVersionId).toBe('v1'));
  await flushAppEffects();
  await screen.findByRole('button', { name: strings.insertActions.chart });
}

describe('Ask Tessallite chart insert uses the agent visual artifact', () => {
  it('settles first-load and checks the deployed version after a persona choice supersedes its storage write', async () => {
    // Bug-11144: the visible header is populated before the initial write
    // settles, so a newer choice can supersede the load's transition.
    let release!: () => void;
    let began!: () => void;
    const blockedWrite = new Promise<void>(resolve => { release = resolve; });
    const writeBegan = new Promise<void>(resolve => { began = resolve; });
    mocks.persistModel.mockImplementationOnce(async (projectId: string, modelId: string) => {
      began();
      await blockedWrite;
      mocks.persistedModelContext = { projectId, modelId };
    });
    render(createElement(App));
    await act(async () => { await writeBegan; });
    expect(mocks.headerProps?.modelId).toBe('m1');
    expect(mocks.persistedDeployedVersionId).toBeNull();
    const selectPersona = mocks.headerProps?.onPersonaSelect as (persona: { id: string; name: string }) => void;
    await act(async () => { selectPersona({ id: 'persona-new', name: 'New persona' }); });
    await act(async () => { release(); });
    await waitFor(() => expect(mocks.persistedPersonaId).toBe('persona-new'));
    // This effect is gated on projectsLoading=false; storage, the rendered
    // scope and the deployed-version reconciliation must all recover.
    await waitFor(() => expect(mocks.persistedDeployedVersionId).toBe('v1'));
    expect(mocks.headerProps?.activePersonaId).toBe('persona-new');
    const chartButton = await screen.findByRole('button', { name: strings.insertActions.chart }) as HTMLButtonElement;
    expect(chartButton.disabled).toBe(false);
  });

  it('routes compact shared-chat notifications through the Excel toast owner', async () => {
    render(createElement(App));
    await waitFor(() => expect(mocks.chatCanvasProps).not.toBeNull());

    expect(mocks.chatCanvasProps?.onNotify).toBe(mocks.showToast);
    expect(mocks.chatCanvasProps?.onResolveNotification).toBe(mocks.resolveToast);
  });

  it.each(['multi_line', 'grouped_bar'])('offers the table and explains the series limit for %s', async chart_type => {
    const rows = chart_type === 'multi_line'
      ? Array.from({ length: 256 }, (_, i) => ({ period: i, account_type: String(i), base_amount: i }))
      : [{ period: 'Q1', ...Object.fromEntries(Array.from({ length: 256 }, (_, i) => [`value${i}`, i])) }];
    mocks.artifact = { ...pieArtifact, chart_type, columns: Object.keys(rows[0]), rows };
    mocks.turn.query_result_sample = rows;
    mocks.turn.query_result_rows = rows.length;
    mocks.turn.result_meta.rows_returned = rows.length;
    mocks.turn.result_meta.total_rows = rows.length;
    mocks.turn.result_meta.total_rows_lower_bound = rows.length;
    await renderReadyApp();
    expect((await screen.findByRole('button', { name: strings.insertActions.insertTable }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(
      expect.stringMatching(/256 series.*255 per chart.*table/i), 'warning',
    ));
    expect(mocks.insertAgentChart).not.toHaveBeenCalled();
  });

  it('inserts the artifact chart: agent type mapped to Excel, artifact columns and rows, no recommendation', async () => {
    const recommend = vi.spyOn(charts, 'recommendChartType');
    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.insertAgentChart).toHaveBeenCalledOnce());
    expect(mocks.insertAgentChart).toHaveBeenCalledWith({
      chartType: 'pie',
      agentChartType: 'pie',
      headers: ['account_type', 'base_amount'],
      rows: [['CREDIT', 23332917.8], ['CURRENT', 23055047.22]],
      plotRows: [['CREDIT', 23332917.8], ['CURRENT', 23055047.22]],
      categoryAxisTitle: 'account_type',
      valueAxisTitle: 'base_amount',
    });
    expect(recommend).not.toHaveBeenCalled();
    expect(mocks.insertChart).not.toHaveBeenCalled();
  });

  it('Bug-11139: a complete result with no group chosen is charted without a second query', async () => {
    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.insertAgentChart).toHaveBeenCalledOnce());
    expect(mocks.executeQuery).not.toHaveBeenCalled();
  });

  it('a sampled result is revalidated under the current scope and keeps its declared chart categories', async () => {
    mocks.turn.query_result_rows = 3;
    mocks.turn.semantic_query = { measures: ['base_amount'], dimensions: ['posted'] };
    mocks.turn.query_result_sample = [
      { base_amount: '23332917.80', posted: '2024-01-02' },
      { base_amount: '23055047.22', posted: '2024-01-01' },
    ];
    mocks.artifact = {
      ...pieArtifact, columns: ['posted', 'base_amount'], rows: mocks.turn.query_result_sample,
      measure_formats: { base_amount: 'percent' },
    };
    // The plugin extraction sends numeric measures as JSON numbers.
    const extractedRows = [
      { base_amount: 23332917.8, posted: '2024-01-02' },
      { base_amount: 23055047.22, posted: '2024-01-01' },
      { base_amount: 100, posted: '2024-01-03' },
    ];
    mocks.executeQuery.mockResolvedValue({
      data: extractedRows,
      annotation: { dimensions: { posted: { title: 'Posted', type: 'date' } } },
      chart_formats: { measure_formats: { base_amount: 'decimal_2dp' }, worksheet_formats: {}, currency_semantics: 'not_applicable' },
      result_meta: { ...mocks.turn.result_meta, rows_returned: 3, total_rows: 3, total_rows_lower_bound: 3 },
    });
    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.insertAgentChart).toHaveBeenCalledOnce());
    expect(mocks.executeQuery).toHaveBeenCalledOnce();
    expect(mocks.executeQuery).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({
      projectId: 'p1', modelId: 'm1', deployedVersionId: 'v1', principalKey: `${mocks.profile.id}:user-1`,
    }));
    expect(mocks.insertAgentChart).toHaveBeenCalledWith(expect.objectContaining({
      chartType: 'pie', columnTypes: ['date'],
      rows: [['2024-01-02', 23332917.8], ['2024-01-01', 23055047.22], ['2024-01-03', 100]],
      formatTokens: [undefined, 'decimal_2dp'],
    }));
  });

  it('uses the extracted member captions when a scoped query returns the same rows in a different order', async () => {
    const exact = '9007199254740993';
    const numeric = { key: 'integer-key', label: exact };
    const text = { key: 'string-key', label: `"${exact}"` };
    mocks.turn.query_result_sample = [
      { account_type: exact, base_amount: '8' }, { account_type: exact, base_amount: '4' },
    ];
    mocks.turn.query_result_rows = 3;
    mocks.artifact = {
      ...pieArtifact, chart_type: 'bar',
      rows: mocks.turn.query_result_sample,
      chart_members: { account_type: [numeric, text] },
    };
    mocks.executeQuery.mockResolvedValue({
      data: [
        { account_type: exact, base_amount: 4 }, { account_type: exact, base_amount: 8 },
        { account_type: null, base_amount: 2 },
      ],
      chart_members: { account_type: [text, numeric, { key: 'null-key', label: 'NULL' }] },
      chart_formats: { measure_formats: { base_amount: null }, worksheet_formats: {}, currency_semantics: 'not_applicable' },
      result_meta: { ...mocks.turn.result_meta, rows_returned: 3, total_rows: 3 },
    });

    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.insertAgentChart).toHaveBeenCalledOnce());
    expect(mocks.insertAgentChart).toHaveBeenCalledWith(expect.objectContaining({
      plotRows: [[text.label, 4], [numeric.label, 8], ['NULL', 2]],
      rows: [[text.label, 4], [numeric.label, 8], ['NULL', 2]],
    }));
  });

  it('a turn whose artifact carries no chart offers the table and inserts no chart', async () => {
    mocks.artifact = { ...pieArtifact, chart_type: null };
    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.noDataToChart, 'info'));
    expect(mocks.insertAgentChart).not.toHaveBeenCalled();
  });

  it('a KPI turn explains that KPIs are values, not charts', async () => {
    mocks.artifact = { ...pieArtifact, chart_type: 'kpi', columns: ['base_amount'], rows: [{ base_amount: '1' }] };
    mocks.turn.query_result_sample = [{ base_amount: '1' }];
    mocks.turn.semantic_query = { measures: ['base_amount'], dimensions: [] };
    mocks.executeQuery.mockResolvedValue({ data: mocks.turn.query_result_sample, result_meta: mocks.turn.result_meta });
    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.chart }));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.kpiChartNotSuitable, 'info'));
    expect(mocks.insertAgentChart).not.toHaveBeenCalled();
  });

  it('Bug-9737, Bug-19599: local pivot receives the citation classification, numeric rows and formats', async () => {
    const answerMeta: Partial<ResultMeta> = {
      annotation: { measures: { base_amount: { format: '#,##0 "k"', worksheet_format: '#,##0" k"' } } },
      currency_columns: { base_amount: 'EUR' },
    };
    Object.assign(mocks.turn.result_meta, answerMeta);
    await renderReadyApp();
    await waitFor(() => expect(mocks.persistedModelContext).toEqual({ projectId: 'p1', modelId: 'm1' }));
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.localPivot }));
    await waitFor(() => expect(mocks.insertLocalPivot).toHaveBeenCalledOnce());
    expect(mocks.insertLocalPivot).toHaveBeenCalledWith(headers, numericRows, {
      rowFields: ['account_type'], dataFields: ['base_amount'], columnFields: [], filterFields: [],
    }, {
      ...annotation,
      measures: { base_amount: { ...annotation.measures!.base_amount, ...answerMeta.annotation!.measures.base_amount } },
    }, undefined, {
      columns: [{ key: 'base_amount', role: 'measure' }, { key: 'account_type', role: 'dimension' }],
      rows: mocks.turn.query_result_sample,
    }, {
      formatTokens: { base_amount: '#,##0 "k"' }, numberFormats: { base_amount: '#,##0" k"' }, currency: 'EUR',
    });
  });

  it('refuses an uncited projected value instead of omitting it from a local pivot', async () => {
    mocks.turn.result_meta.column_roles = { base_amount: 'measure', account_type: 'dimension', average: 'measure' };
    mocks.turn.query_result_sample = mocks.turn.query_result_sample.map(row => ({ ...row, average: 12 }));
    await renderReadyApp();
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.localPivot }));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(
      templates.toasts.localPivotUnconfirmedMeasures(['average']), 'warning',
    ));
    expect(mocks.insertLocalPivot).not.toHaveBeenCalled();
  });

  it('Bug-10388: a value field the model marks non-additive is refused before any pivot is built', async () => {
    mocks.getMeasures.mockResolvedValue([
      { id: 'm1', name: 'base_amount', display_name: 'Base amount', default_agg: 'avg', measure_type: 'standard', is_additive: false },
    ]);
    await renderReadyApp();
    await waitFor(() => expect(mocks.persistedModelContext).toEqual({ projectId: 'p1', modelId: 'm1' }));
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.localPivot }));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(
      templates.toasts.localPivotUnsafeMeasures(['Base amount']), 'warning',
    ));
    expect(mocks.insertLocalPivot).not.toHaveBeenCalled();
  });

  it('Bug-10593: a failed measure-list load asks to retry and names no measure as unsafe', async () => {
    await renderReadyApp();
    await waitFor(() => expect(mocks.persistedModelContext).toEqual({ projectId: 'p1', modelId: 'm1' }));
    mocks.getMeasures.mockRejectedValue(new Error('503 Service Unavailable'));
    fireEvent.click(await screen.findByRole('button', { name: strings.insertActions.localPivot }));
    await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith(
      strings.toasts.localPivotCatalogueUnavailable, 'warning',
    ));
    expect(mocks.showToast).not.toHaveBeenCalledWith(
      templates.toasts.localPivotUnsafeMeasures(['Base amount']), 'warning',
    );
    // Still fails closed: no pivot without the additivity check.
    expect(mocks.insertLocalPivot).not.toHaveBeenCalled();
  });
});

describe('Bug-10306: drill-through on a table whose details could not be read', () => {
  it('says to try again instead of "not a Tessallite table"', async () => {
    // No Excel host in this test: the workbook-metadata read fails, which is
    // exactly the transient failure the bug describes.
    mocks.readCellValue.mockResolvedValue({ address: 'Sheet1!B2', value: 42, formula: '' });
    render(createElement(App));
    await waitFor(() => expect(mocks.headerProps?.onOpenDrill).toBeTypeOf('function'));
    await act(async () => {
      await (mocks.headerProps!.onOpenDrill as () => Promise<void>)();
    });
    expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.drillMetadataUnavailable, 'error');
    expect(mocks.showToast).not.toHaveBeenCalledWith(strings.toasts.selectCellForDrill, 'info');
  });
});

it('attributes a saved table drill to the original model even after a pane change', async () => {
  mocks.readCellValue.mockResolvedValue({ address: 'Sheet1!B2', value: 42, formula: '' });
  vi.spyOn(cellContext, 'resolveCellContext').mockResolvedValueOnce({
    type: 'plugin-table', projectId: 'saved-project', modelId: 'saved-model',
    measureId: 'sales', personaId: 'saved-persona', deployedVersionId: 'A1', factGroupId: 'sales-group',
  });
  await renderReadyApp();
  await act(async () => { await (mocks.headerProps!.onOpenDrill as () => Promise<void>)(); });
  expect(mocks.drillPanelProps).toMatchObject({
    open: true, projectId: 'saved-project', modelId: 'saved-model',
    context: { persona_id: 'saved-persona', expected_deployed_version_id: 'A1', fact_group_id: 'sales-group' },
  });
});

it('asks to reinsert an unversioned table instead of borrowing the pane deployment', async () => {
  mocks.readCellValue.mockResolvedValue({ address: 'Sheet1!B2', value: 42, formula: '' });
  vi.spyOn(cellContext, 'resolveCellContext').mockResolvedValueOnce({
    type: 'plugin-table', projectId: 'saved-project', modelId: 'saved-model', measureId: 'sales',
  });
  await renderReadyApp();
  await act(async () => { await (mocks.headerProps!.onOpenDrill as () => Promise<void>)(); });
  expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.drillDeploymentUnknown, 'error');
  expect(mocks.drillPanelProps?.open).toBeFalsy();
});

describe('drill-through on a CUBE formula follows the workbook connection', () => {
  const OTHER = { endpoint: 'https://gateway.example.com/api/v1/xmla/?model_id=other-model', catalog: 'acme__sales__other' };

  it.each([
    ['no connection is recorded', null, strings.toasts.cubeDrillConnectionNotRecorded],
    ['the connection is recorded for another scope', OTHER,
      templates.toasts.cubeDrillConnectionOtherScope(OTHER.endpoint, OTHER.catalog)],
  ])('refuses to drill in the pane selection when %s', async (_case, recorded, message) => {
    mocks.readCellValue.mockResolvedValue({
      address: 'Sheet1!B2', value: 100, formula: '=CUBEVALUE("Tessallite","[Measures].[base_amount]")',
    });
    render(createElement(App));
    await waitFor(() => expect(mocks.headerProps?.onOpenDrill).toBeTypeOf('function'));
    if (recorded) {
      vi.stubGlobal('Office', { context: { document: { settings: {
        get: (key: string) => (key === 'tessallite_native_connection' ? recorded : null),
        set: () => undefined, saveAsync: (done: (result: unknown) => void) => done({ status: 'succeeded' }),
      } } } });
    }
    try {
      await act(async () => {
        await (mocks.headerProps!.onOpenDrill as () => Promise<void>)();
      });
    } finally {
      vi.unstubAllGlobals();
    }
    expect(mocks.showToast).toHaveBeenCalledWith(message, 'error');
  });

  // The workbook records the pane's own connection: the plain gateway address
  // and qualified catalog the model's Office Data Connection file creates.
  const PANE = { endpoint: 'https://gateway.example.com/api/v1/xmla/', catalog: 'acme__project__model' };

  // The pane's connection is confirmed and saved; `change` runs before the
  // workbook is reopened, and the drill reads what the document saved.
  async function drillOn(formula: string, change: () => Promise<void> = async () => {}): Promise<void> {
    mocks.activeProfile = { ...mocks.profile, id: 'profile-1', serverUrl: 'https://gateway.example.com', tenantId: 'acme' };
    configureApiClient(mocks.activeProfile.serverUrl, undefined, 'jwt');
    mocks.readCellValue.mockResolvedValue({ address: 'Sheet1!B2', value: 100, formula });
    await renderReadyApp();
    // Only the shim's workbook settings: this App test runs without an Excel host.
    const excel = installExcelShim();
    const office = (globalThis as unknown as { Office?: unknown }).Office;
    excel.restore();
    vi.stubGlobal('Office', office);
    try {
      expect(await recordNativeConnection(PANE)).toBe(true);
      await change();
      excel.workbook.reloadSettings();
      await act(async () => {
        await (mocks.headerProps!.onOpenDrill as () => Promise<void>)();
      });
    } finally {
      vi.unstubAllGlobals();
    }
  }

  it('drills through a formula on the recorded Tessallite connection', async () => {
    await drillOn('=CUBEVALUE("Tessallite","[Measures].[base_amount]")');
    expect(mocks.drillPanelProps).toEqual(expect.objectContaining({ open: true, measureId: 'm1', modelId: 'm1' }));
  });

  it('refuses to drill once the connection wizard withdrew the confirmation, after the workbook is reopened', async () => {
    await drillOn('=CUBEVALUE("Tessallite","[Measures].[base_amount]")', async () => {
      expect(await withdrawNativeConnection()).toBe(true);
    });
    expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.cubeDrillConnectionNotRecorded, 'error');
    expect(mocks.drillPanelProps?.open).toBe(false);
  });

  it.each([
    ['names another workbook connection', '=CUBEVALUE("Other OLAP","[Measures].[base_amount]")'],
    ['takes its connection from a cell', '=CUBEVALUE($A$1,"[Measures].[base_amount]")'],
  ])('refuses a formula that %s, though the pane has a measure of that name', async (_case, formula) => {
    await drillOn(formula);
    expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.cubeDrillConnectionNotTessallite, 'error');
    expect(mocks.drillPanelProps?.open).toBe(false);
  });
});

describe('Bug-10155: formula binding warning follows a user attempt', () => {
  const KPI_FORMULA = '=TESSALLITE.KPI("demo","revenue_kpi")';

  // The detail the real writers attach: the written range (its `values` were
  // loaded in the writer's batch) and the formulas written to it.
  function dispatchAttempt(values: unknown): void {
    window.dispatchEvent(new CustomEvent(FORMULA_ATTEMPT_EVENT, {
      detail: { range: { formulas: [[KPI_FORMULA]], values }, formulas: [[KPI_FORMULA]] },
    }));
  }

  async function runProbeWindow(): Promise<void> {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(FORMULA_BINDING_PROBE_TIMEOUT_MS);
    });
  }

  it('keeps login-before-first-formula neutral and does not read a stale heartbeat', async () => {
    render(createElement(App));
    await flushAppEffects();

    expect(screen.queryByTestId('functions-unbound-banner')).toBeNull();
    expect(mocks.getCfHeartbeat).not.toHaveBeenCalled();
  });

  it('clears the warning when the attempted formula produces a current acknowledgement', async () => {
    vi.useFakeTimers();
    render(createElement(App));
    await flushAppEffects();

    await act(async () => { dispatchAttempt([['#NAME?']]); });
    await runProbeWindow();
    expect(screen.getByTestId('functions-unbound-banner')).toBeDefined();

    mocks.cfHeartbeat = Date.now() + 1;
    await act(async () => {
      dispatchAttempt([['#BUSY!']]);
      await Promise.resolve();
    });
    await flushAppEffects();

    expect(screen.queryByTestId('functions-unbound-banner')).toBeNull();
  });

  it('shows the recovery warning when the written cells read #NAME? and nothing acknowledges', async () => {
    vi.useFakeTimers();
    render(createElement(App));
    await flushAppEffects();

    mocks.cfHeartbeat = 1;
    await act(async () => { dispatchAttempt([['#NAME?']]); });
    await runProbeWindow();

    expect(screen.getByTestId('functions-unbound-banner')).toBeDefined();
  });

  // Reopened 2026-09-29: the owner saw the banner in normal use. A lazy runtime
  // that has not started (or answered) within the window is not unbound.
  it('stays neutral when a lazily starting runtime has not acknowledged yet (#BUSY!)', async () => {
    vi.useFakeTimers();
    render(createElement(App));
    await flushAppEffects();

    mocks.cfHeartbeat = 1; // stale: older than the attempt
    await act(async () => { dispatchAttempt([['#BUSY!']]); });
    await runProbeWindow();

    expect(screen.queryByTestId('functions-unbound-banner')).toBeNull();
  });

  it('stays neutral when the function executed but returned an error (no acknowledgement)', async () => {
    vi.useFakeTimers();
    render(createElement(App));
    await flushAppEffects();

    // The runtime acknowledges only after a successful context read; a cell
    // that ran and failed (#VALUE!) proves the function IS bound.
    await act(async () => { dispatchAttempt([['#VALUE!']]); });
    await runProbeWindow();

    expect(screen.queryByTestId('functions-unbound-banner')).toBeNull();
  });

  it('stays neutral when the written cells were never read back (idle / no evidence)', async () => {
    vi.useFakeTimers();
    render(createElement(App));
    await flushAppEffects();

    const unsynced = {
      formulas: [[KPI_FORMULA]],
      get values(): unknown { throw new Error('PropertyNotLoaded'); },
    };
    await act(async () => {
      window.dispatchEvent(new CustomEvent(FORMULA_ATTEMPT_EVENT, {
        detail: { range: unsynced, formulas: [[KPI_FORMULA]] },
      }));
    });
    await runProbeWindow();

    expect(screen.queryByTestId('functions-unbound-banner')).toBeNull();
  });
});

// Native R8: login recovered, but an existing allowed formula stayed #N/A.
describe('reauthentication with an existing workbook scope', () => {
  function installSessionStorage(profiles: typeof mocks.profile[] = []) {
    const values: Record<string, string> = {
      tessallite_jwt: mocks.grant, tessallite_profiles: JSON.stringify(profiles),
      tessallite_session_profile: JSON.stringify(mocks.profile),
      'tessallite_workbook_scope:wb-test': JSON.stringify({
        profile: mocks.profile, modelContext: { projectId: 'p1', modelId: 'm1' },
        personaId: null, factGroupId: null, deployedVersionId: null,
      }),
    };
    const storage = {
      getItem: async (key: string) => values[key] ?? null,
      setItem: async (key: string, value: string) => { values[key] = value; },
    };
    vi.stubGlobal('OfficeRuntime', { storage });
    return storage;
  }

  it.each(['sign out', 'training', 'production'])('clears the previous worksheet result after pane disposal on %s', async choice => {
    markOfficeReady();
    mocks.grant = 'session-A';
    const profiles = ['training', 'production'].map(id => ({
      ...mocks.profile, id, serverUrl: `https://${id}.example`, name: 'analyst@example.com', email: 'analyst@example.com',
    }));
    const storage = installSessionStorage(profiles);
    const runtime = await vi.importActual<typeof import('../utils/storage')>('../utils/storage');
    const functions = await vi.importActual<typeof import('../functions')>('../functions');
    const fetch = vi.fn(async () => Response.json({ access_token: 'session-B' }));
    vi.stubGlobal('fetch', fetch);
    render(createElement(App));
    await flushAppEffects();
    expect(mocks.headerProps?.modelId).toBe('m1');
    mocks.applyTransition.mockImplementation(functions.applyContextTransition);
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    const readCell = async () => {
      const { jwt, modelContext } = await runtime.getFunctionRuntimeContext();
      return jwt === mocks.grant && modelContext?.modelId === 'm1' ? 42 : null;
    };
    let result = await readCell();
    expect(result).toBe(42);
    let calculating = false;
    let failSync = choice === 'sign out';
    const sync = vi.fn(async () => {
      await pending;
      if (failSync) throw new Error('Excel unavailable');
      if (calculating) result = await readCell();
    });
    vi.stubGlobal('Excel', { run: async (run: Function) => run({
      workbook: { worksheets: { load: vi.fn(), items: [{ calculate: () => { calculating = true; } }] } },
      sync,
    }) });
    fireEvent.click(screen.getByRole('button', { name: strings.app.settingsAria }));
    if (choice === 'sign out') {
      fireEvent.click(screen.getByRole('menuitem', { name: strings.app.signOut }));
    } else {
      fireEvent.click(screen.getByText(`${strings.profileSwitcher.switchProfileAria}…`));
      if (choice === 'production') {
        fireEvent.click(screen.getByRole('button', { name: /Remove .*training.example/ }));
        const dialog = screen.getByRole('dialog');
        expect(dialog.textContent).toContain('https://training.example');
        fireEvent.click(within(dialog).getByRole('button', { name: strings.profileSwitcher.remove }));
        await flushAppEffects();
        expect(JSON.parse((await storage.getItem('tessallite_profiles'))!)).toEqual([profiles[1]]);
        fireEvent.click(await screen.findByRole('button', { name: strings.app.settingsAria }));
        fireEvent.click(screen.getByText(`${strings.profileSwitcher.switchProfileAria}…`));
      }
      if (choice === 'training') {
        const write = storage.setItem;
        let refused = false;
        vi.spyOn(storage, 'setItem').mockImplementation(async (key, value) => {
          if (!refused && key === 'tessallite_jwt') {
            refused = true;
            throw new Error('write failed');
          }
          await write(key, value);
        });
      }
      fireEvent.click(screen.getByRole('menuitem', { name: new RegExp(choice + '.example') }));
      if (choice === 'training') {
        fireEvent.click(await screen.findByRole('button', { name: strings.app.retry }));
      }
    }
    try {
      await waitFor(() => expect(sync).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('banner')).toBeNull();
      expect(getApiClientSession().jwt).toBeNull();
      expect((await runtime.getFunctionRuntimeContext()).jwt).toBeNull();
      expect(result).toBe(42);
    } finally {
      await act(async () => { release(); });
    }
    if (failSync) {
      failSync = false;
      fireEvent.click(await screen.findByRole('button', { name: strings.app.retry }));
    }
    const form = await screen.findByRole('form');
    expect(result).toBeNull();
    if (choice !== 'sign out') {
      expect((screen.getByLabelText(strings.login.serverUrl) as HTMLInputElement).value).toBe(`https://${choice}.example`);
      const password = screen.getByLabelText(strings.login.password) as HTMLInputElement;
      expect(password.value).toBe('');
      vi.spyOn(catalogue, 'getProjects').mockResolvedValueOnce([]);
      fireEvent.change(password, { target: { value: 'entered' } });
      await act(async () => { fireEvent.submit(form); });
      expect(getApiClientSession().jwt).toBe('session-B');
      expect(result).toBeNull();
    }
  });

  it.each(['expiry', 'refusal'])('loads only the replacement catalogue after %s', async reason => {
    markOfficeReady();
    const now = Math.floor(Date.now() / 1000);
    vi.useFakeTimers({ now: now * 1000 });
    mocks.grant = 'header.' + btoa(JSON.stringify({
      iat: now, exp: now + 60, excel_deadline: now + 600,
    })) + '.sig';
    const fetch = vi.fn();
    vi.stubGlobal('fetch', fetch);
    // The only remembered connection is not the one this workbook uses.
    installSessionStorage([{ ...mocks.profile, id: 'other', serverUrl: 'https://other.example', email: 'other@example.com' }]);
    const projects = vi.spyOn(catalogue, 'getProjects');
    const models = vi.spyOn(catalogue, 'getModels');
    projects.mockResolvedValueOnce([{ id: 'a', slug: 'a', name: 'Private A' }, { id: 'late', slug: 'late', name: 'Other A' }]);
    models.mockResolvedValueOnce([{ id: 'ma', slug: 'ma', deployed: true, name: 'Model A' }]);
    let finishA!: () => void;
    models.mockImplementationOnce(() => new Promise(resolve => {
      finishA = () => resolve([{ id: 'late-a', slug: 'late-a', deployed: true, name: 'Delayed A' }]);
    }));
    render(createElement(App));
    await flushAppEffects();
    const header = () => screen.getByRole('button', { name: strings.app.scopeSelectorAria });
    expect(header().textContent).toContain('Private A');
    expect(header().textContent).toContain('Model A');
    expect(mocks.persistedModelContext).toEqual({ projectId: 'a', modelId: 'ma' });
    await act(async () => { (mocks.headerProps!.onProjectChange as (id: string) => void)('late'); });
    if (reason === 'refusal') {
      fetch.mockResolvedValueOnce(new Response(null, { status: 401 }));
      window.dispatchEvent(new Event('keydown'));
    }
    await act(() => vi.advanceTimersByTimeAsync(reason === 'expiry' ? 60000 : 30000));
    const form = screen.getByRole('form');
    expect((screen.getByLabelText(strings.login.serverUrl) as HTMLInputElement).value).toBe(mocks.profile.serverUrl);
    expect((screen.getByLabelText(strings.login.email) as HTMLInputElement).value).toBe(mocks.profile.email);
    let finishB!: () => void;
    projects.mockImplementationOnce(() => new Promise(resolve => {
      finishB = () => resolve([{ id: 'b', slug: 'b', name: 'Private B' }]);
    }));
    models.mockResolvedValueOnce([{ id: 'mb', slug: 'mb', deployed: true, name: 'Model B' }, { id: 'b2', slug: 'b2', deployed: true, name: 'Second B' }]);
    fetch.mockResolvedValueOnce(Response.json({ access_token: 'replacement' }));
    for (const [label, value] of [
      [strings.login.serverUrl, mocks.profile.serverUrl], [strings.login.tenant, 'other'],
      [strings.login.email, 'b@example.com'], [strings.login.password, 'entered'],
    ]) fireEvent.change(screen.getByLabelText(label), { target: { value } });
    await act(async () => { fireEvent.submit(form); });
    expect(header().textContent).not.toMatch(/Private A|Other A|Model A/);
    await act(async () => { finishB(); });
    await act(async () => { finishA(); });
    expect(header().textContent).toContain('Private B');
    expect(header().textContent).toContain('Model B');
    fireEvent.click(header());
    const [project, model] = screen.getAllByRole('combobox');
    fireEvent.mouseDown(project);
    expect(screen.getAllByRole('option').map(o => o.textContent)).toEqual(['Private B']);
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'Escape' });
    await act(() => vi.advanceTimersByTimeAsync(500));
    fireEvent.mouseDown(model);
    expect(screen.getAllByRole('option').map(o => o.textContent)).toEqual(['Model B', 'Second B']);
    fireEvent.click(screen.getByRole('option', { name: 'Second B' }));
    await flushAppEffects();
    expect(mocks.persistedModelContext).toEqual({ projectId: 'b', modelId: 'b2' });
  });

  it('reports a failed recalculation as such while the project and model stay loaded', async () => {
    const applied = mocks.applyTransition.getMockImplementation()!;
    mocks.applyTransition.mockImplementation(async (options: unknown) => {
      await applied(options);
      throw new Error('recalculation failed');
    });
    render(createElement(App));
    expect(await screen.findByText(strings.connection.valuesStale)).toBeDefined();
    expect(screen.queryByText(strings.projects.loadFailed)).toBeNull();
    await act(async () => { (mocks.headerProps!.onProjectChange as (id: string) => void)('p1'); });
    await flushAppEffects();
    expect(screen.getByText(strings.connection.valuesStale)).toBeDefined();
    expect(mocks.headerProps?.modelId).toBe('m1');
    expect(mocks.showToast).not.toHaveBeenCalledWith(strings.projects.loadFailed, 'error');
  });

  it('resubmits refresh after login while preserving the committed model and persona', async () => {
    const view = render(createElement(App));
    await waitFor(() => expect(mocks.persistedModelContext).toEqual({ projectId: 'p1', modelId: 'm1' }));
    await flushAppEffects();
    mocks.persistedPersonaId = 'business';
    mocks.applyTransition.mockClear();
    mocks.authState = 'unauthenticated';
    view.rerender(createElement(App));
    await flushAppEffects();
    expect(mocks.applyTransition).not.toHaveBeenCalled();
    mocks.authState = 'authenticated';
    view.rerender(createElement(App));
    await waitFor(() => expect(mocks.applyTransition).toHaveBeenCalledOnce());
    expect(mocks.persistedModelContext).toEqual({ projectId: 'p1', modelId: 'm1' });
    expect(mocks.persistedPersonaId).toBe('business');
  });
});
