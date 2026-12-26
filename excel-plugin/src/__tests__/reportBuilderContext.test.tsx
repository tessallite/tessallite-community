/**
 * ReportBuilder caller-side context behaviour, rendered for real with its
 * data hooks and child panels stubbed:
 *
 * - Bug-9563: the Query Trace receives the model and persona NAMES that
 *   ReportBuilder resolves from their ids (TraceModal.test only proves the
 *   modal renders names it is handed).
 * - Bug-8275 (Bug-8153 residual): switching the model clears the report
 *   zones, so stale field ids are never run against another model.
 */
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { buildMeasureFilters, buildZoneFilters, ReportQueryError } from '../utils/zoneQuery';
import type { PropsWithChildren } from 'react';
import type { ZoneItem } from '../components/ReportBuilder/ZoneMappingGrid';
import { selectedCompatibilityIds } from '../utils/fieldCompatibility';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { previewNamedSet } from '../api/modelService';
import ReportBuilder from '../components/ReportBuilder/ReportBuilder';
import { apiClient } from '../api/client';
import { refreshTables } from '../utils/tableRefresh';
import { kpiForDisplay } from '../utils/kpiValue';
import { CELL_MESSAGES } from '../utils/cellMessages';
import { resolveCellContext } from '../utils/cellContext';
import type { DiscoverMembersResponse, Kpi, Measure, NamedSet } from '../types/tessallite';
import { getTableMetadata, getEntityManifest, _resetWorkbookIdCache, LockAcquireTimeoutError } from '../utils/workbookMetadata';
import { installExcelShim } from '../../tests-harness/lib/excelShim';
import { REPORT_TEMPLATES, type ReportTemplate } from '../utils/reportTemplates';
import { ROW_SECURITY_DENY_ALL_RULE_ID } from '../utils/rowSecurity';
import { nativeConnectionTarget, recordNativeConnection, withdrawNativeConnection } from '../utils/nativeConnection';
import { strings, templates } from '../i18n/strings';

const mocks = vi.hoisted(() => ({
  zoneProps: null as null | { items: ZoneItem[]; insertDisabledReason?: string | null; onInsertTable: () => Promise<void>;
    onInsertChart: () => Promise<void>;
    onInsertLocalPivot: () => Promise<void>;
    onUpdateFilter: (id: string, operator: string, values: string[]) => void;
    onRemove: (id: string, zone: ZoneItem['zone']) => void },
  selectTemplate: null as null | ((template: ReportTemplate) => void),
  measureLibraryProps: null as null | {
    measures: Measure[];
    onAddToValues: (id: string) => void;
    onInsertMeasureAsFunction: (id: string) => Promise<void>;
  },
  dimensionLibraryProps: null as null | {
    onPreviewMembers: (id: string) => Promise<void>;
    onCloseMemberPreview: () => void;
    memberPreviewDimId: string | null;
    memberPreview: DiscoverMembersResponse | null;
    membersPreviewLoading: boolean;
    onAddToFilter: (id: string) => void; onAddToRows: (id: string) => void; onAddToColumns: (id: string) => void,
  },
  kpiLibraryProps: null as null | {
    selectedKpiIds: string[];
    onAddKpiToValues: (kpi: Kpi) => void;
    onToggleKpi: (kpi: Kpi) => void;
    onInsertKpi: (kpi: Kpi, mode: string) => Promise<void>;
    onInsertKpiAsFormulas: (kpi: Kpi) => Promise<void>;
    onInsertScorecard: () => Promise<void>;
  },
  namedSetLibraryProps: null as null | { onAddToRows: (ns: NamedSet) => void; onInsertAsFormulas: (ns: NamedSet, memberCount: number) => Promise<void> },
  kpis: [] as Kpi[],
  discoverMembers: vi.fn(),
  evaluateKpiBatch: vi.fn(),
  insertLiteral: vi.fn(),
  insertKpiFormulas: vi.fn(),
  insertKpiStatusOnly: vi.fn(),
  insertKpiScorecard: vi.fn(),
  insertNamedSetAsFormulas: vi.fn(),
  previewNamedSet: vi.fn(),
  reportNamedSetUsage: vi.fn(),
  reportKpiUsage: vi.fn(),
  getInsertMode: vi.fn(),
  showToast: vi.fn(),
  compatibility: vi.fn(),
  getFieldCompatibility: vi.fn(),
  insertTable: vi.fn(),
  useWorkbook: false,
  executeQuery: vi.fn(),
  traceProps: null as null | { modelName: string | null; personaName: string | null },
  confirm: vi.fn(),
  insertFormula: vi.fn(),
  connWizardProps: null as null | { open: boolean; serverUrl: string; catalog: string;
    scope?: Parameters<typeof nativeConnectionTarget>[2] },
  cubeWizardProps: null as null | { onInsertFormula: (formula: string, targetCell: string) => void },
}));

const MEASURES: Measure[] = [
  { id: 'meas-1', name: 'revenue', display_name: 'Revenue', default_agg: 'sum', measure_type: 'standard', is_additive: true },
  { id: 'meas-2', name: 'cost', display_name: 'Cost', default_agg: 'sum', measure_type: 'standard', is_additive: true },
];
const DIMENSIONS = [
  { id: 'product', name: 'product', display_name: 'Product', data_type: 'string', source_type: 'dim' as const },
  { id: 'region', name: 'region', display_name: 'Region', data_type: 'string', source_type: 'dim' as const },
  { id: 'channel', name: 'channel', display_name: 'Channel', data_type: 'string', source_type: 'dim' as const },
  { id: 'ordered', name: 'order_date', display_name: 'Order date', data_type: 'date', source_type: 'dim' as const, is_time_dimension: true },
  { id: 'posted', name: 'posting_date', display_name: 'Posting date', data_type: 'date', source_type: 'dim' as const },
  { id: 'year', name: 'year', display_name: 'Year', data_type: 'integer', source_type: 'dim' as const },
];
const PERSONAS = [
  { id: 'persona-1', name: 'Finance Analyst' },
  { id: 'persona-2', name: 'Regional Manager' },
];

vi.mock('../hooks/useModel', () => {
  const ok = (data: unknown) => ({ data, isLoading: false });
  return {
    useMeasures: () => ok(MEASURES),
    useDimensions: () => ok(DIMENSIONS),
    useHierarchies: () => ok([]),
    useKpis: () => ok(mocks.kpis),
    useNamedSets: () => ok([]),
    useGlossary: () => ok([]),
    useAliasMap: () => ok(undefined),
    useFieldCompatibility: (...args: unknown[]) => { mocks.compatibility(...args); return ok(undefined); },
    usePersonas: () => ok(PERSONAS),
  };
});
vi.mock('../hooks/useExcel', async (original) => {
  const actual = await original<typeof import('../hooks/useExcel')>();
  return {
    ...actual,
    useExcel: (...args: Parameters<typeof actual.useExcel>) => {
      const workbook = actual.useExcel(...args);
      return mocks.useWorkbook ? workbook : {
        insertTable: mocks.insertTable,
        insertLiteral: mocks.insertLiteral,
        insertKpiFormulas: mocks.insertKpiFormulas,
        insertKpiStatusOnly: mocks.insertKpiStatusOnly,
        insertKpiScorecard: mocks.insertKpiScorecard,
        insertNamedSetAsFormulas: mocks.insertNamedSetAsFormulas,
        insertFormula: mocks.insertFormula,
      };
    },
  };
});
vi.mock('../components/Toast/ToastProvider', () => ({ useToast: () => ({ showToast: mocks.showToast }) }));
vi.mock('../components/Confirm/ConfirmProvider', () => ({ useConfirm: () => mocks.confirm }));
vi.mock('../utils/storage', async (original) => ({
  ...await original<typeof import('../utils/storage')>(),
  getModelContext: async () => ({ projectId: 'proj-1', modelId: 'model-a' }),
  getInsertMode: mocks.getInsertMode,
  setInsertMode: async () => undefined,
}));
vi.mock('../utils/workbookMetadata', async (original) => ({
  ...await original<typeof import('../utils/workbookMetadata')>(),
  checkStaleEntities: async () => [],
  updateManifestStatuses: async () => undefined,
}));
vi.mock('../functions', () => ({ refreshCustomFunctionValues: vi.fn() }));
vi.mock('../api/modelService', () => ({
  reportNamedSetUsage: mocks.reportNamedSetUsage, reportKpiUsage: mocks.reportKpiUsage, previewNamedSet: mocks.previewNamedSet,
  getHierarchyDetail: vi.fn(), evaluateKpiBatch: mocks.evaluateKpiBatch,
  getFieldCompatibility: mocks.getFieldCompatibility,
}));
vi.mock('../api/queryRouter', () => ({ executeQuery: mocks.executeQuery, discoverMembers: mocks.discoverMembers }));
vi.mock('../components/ReportBuilder/ZoneMappingGrid', () => ({
  default: (props: NonNullable<typeof mocks.zoneProps>) => { mocks.zoneProps = props; return <div data-testid="zone-actions" />; },
}));
vi.mock('../components/ReportBuilder/MeasureLibrary', () => ({
  default: (props: NonNullable<typeof mocks.measureLibraryProps>) => { mocks.measureLibraryProps = props; return null; },
}));
vi.mock('../components/QueryTrace/TraceModal', () => ({
  default: (props: { modelName: string | null; personaName: string | null }) => { mocks.traceProps = props; return null; },
}));
vi.mock('../components/ReportBuilder/DimensionLibrary', () => ({ default: (props: NonNullable<typeof mocks.dimensionLibraryProps>) => {
  mocks.dimensionLibraryProps = props;
  return null;
} }));
vi.mock('../components/ReportBuilder/HierarchyLibrary', () => ({ default: () => null }));
vi.mock('../components/ReportBuilder/KpiLibrary', () => ({
  default: (props: NonNullable<typeof mocks.kpiLibraryProps>) => {
    mocks.kpiLibraryProps = props;
    return null;
  },
}));
vi.mock('../components/ReportBuilder/NamedSetLibrary', () => ({
  default: (props: NonNullable<typeof mocks.namedSetLibraryProps>) => { mocks.namedSetLibraryProps = props; return null; },
}));
vi.mock('../components/ReportBuilder/TemplatePicker', () => ({
  default: ({ onSelect }: { onSelect: (template: ReportTemplate) => void }) => {
    mocks.selectTemplate = onSelect;
    return null;
  },
}));
vi.mock('../components/ReportBuilder/RefreshDetailsPanel', () => ({ default: () => <div data-testid="refresh-details" /> }));
vi.mock('../components/CubeFunctions/CubeFormulaWizard', () => ({
  default: (props: NonNullable<typeof mocks.cubeWizardProps>) => { mocks.cubeWizardProps = props; return null; },
}));
vi.mock('../components/Connection/LiveConnectionWizard', () => ({
  default: (props: NonNullable<typeof mocks.connWizardProps>) => { mocks.connWizardProps = props; return null; },
}));

const MODELS = [
  { id: 'model-a', name: 'Sales Model', slug: 'sales' },
  { id: 'model-b', name: 'Inventory Model', slug: 'inventory' },
];

function props(modelId: string, personaId: string | null) {
  return { tenantSlug: 'tenant', projectSlug: 'project', projectId: 'proj-1', modelId, serverUrl: 'https://cleo:8080', personaId, modelsList: MODELS };
}

beforeEach(() => {
  mocks.kpiLibraryProps = null;
  mocks.kpis = [];
  mocks.evaluateKpiBatch.mockReset();
  mocks.discoverMembers.mockReset();
  mocks.getInsertMode.mockReset().mockResolvedValue('live');
  mocks.showToast.mockClear();
  mocks.namedSetLibraryProps = null;
  mocks.reportNamedSetUsage.mockReset().mockResolvedValue(undefined);
  mocks.reportKpiUsage.mockReset().mockResolvedValue(undefined);
  for (const insert of [mocks.insertLiteral, mocks.insertKpiFormulas, mocks.insertKpiStatusOnly, mocks.insertKpiScorecard, mocks.insertNamedSetAsFormulas]) {
    insert.mockReset().mockResolvedValue('Sheet1!A1');
  }
  mocks.zoneProps = null;
  mocks.selectTemplate = null;
  mocks.measureLibraryProps = null;
  mocks.dimensionLibraryProps = null;
  mocks.compatibility.mockClear();
  mocks.getFieldCompatibility.mockReset();
  mocks.traceProps = null;
  mocks.useWorkbook = false;
  mocks.insertTable.mockReset(); mocks.executeQuery.mockReset();
  mocks.insertFormula.mockReset().mockResolvedValue(true);
  mocks.connWizardProps = null;
  mocks.cubeWizardProps = null;
});
afterEach(() => cleanup());

it('keeps only the current dimension preview across switching, closing and reopening', async () => {
  const pending: Array<(response: DiscoverMembersResponse) => void> = [];
  mocks.discoverMembers.mockImplementation(() => new Promise(resolve => pending.push(resolve)));
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);

  let earlier!: Promise<void>;
  let later!: Promise<void>;
  act(() => { earlier = mocks.dimensionLibraryProps!.onPreviewMembers('product'); });
  act(() => { later = mocks.dimensionLibraryProps!.onPreviewMembers('region'); });
  const regions = { members: [{ key: 'West', name: 'West' }] };
  await act(async () => { pending[1](regions); await later; });
  await act(async () => { pending[0]({ members: [{ key: 'A', name: 'Product A' }] }); await earlier; });
  expect(mocks.dimensionLibraryProps!.memberPreviewDimId).toBe('region');
  expect(mocks.dimensionLibraryProps!.memberPreview).toEqual(regions);

  act(() => { earlier = mocks.dimensionLibraryProps!.onPreviewMembers('product'); });
  act(() => mocks.dimensionLibraryProps!.onCloseMemberPreview());
  act(() => { later = mocks.dimensionLibraryProps!.onPreviewMembers('product'); });
  expect(mocks.dimensionLibraryProps!.memberPreviewDimId).toBe('product');

  await act(async () => { pending[2]({ members: [{ key: 'A', name: 'Product A' }] }); await earlier; });
  expect(mocks.dimensionLibraryProps!.memberPreview).toBeNull();
  expect(mocks.dimensionLibraryProps!.membersPreviewLoading).toBe(true);

  const reopened = { members: [{ key: 'B', name: 'Product B' }] };
  await act(async () => { pending[3](reopened); await later; });
  expect(mocks.dimensionLibraryProps!.memberPreview).toEqual(reopened);
  await act(async () => mocks.dimensionLibraryProps!.onPreviewMembers('product'));
  expect(mocks.dimensionLibraryProps!.memberPreviewDimId).toBeNull();
  expect(mocks.dimensionLibraryProps!.memberPreview).toBeNull();

  act(() => { earlier = mocks.dimensionLibraryProps!.onPreviewMembers('product'); });
  act(() => mocks.dimensionLibraryProps!.onCloseMemberPreview());
  expect(mocks.dimensionLibraryProps!.memberPreviewDimId).toBeNull();
  expect(mocks.dimensionLibraryProps!.membersPreviewLoading).toBe(false);
  await act(async () => {
    pending[4]({ members: [], security_rules_applied: [ROW_SECURITY_DENY_ALL_RULE_ID] });
    await earlier;
  });
  expect(mocks.showToast).not.toHaveBeenCalled();
});

it('explains a refused static measure without changing the cell', async () => {
  mocks.getInsertMode.mockResolvedValue('static');
  mocks.executeQuery.mockRejectedValueOnce(new ReportQueryError(CELL_MESSAGES.precisionLoss));
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);
  await act(async () => mocks.measureLibraryProps!.onInsertMeasureAsFunction('meas-1'));
  expect(mocks.insertLiteral).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenCalledWith(CELL_MESSAGES.precisionLoss, 'error');
});

it('checks only the numeric KPI cells being inserted before writing a literal block', async () => {
  const kpi = { id: 'margin', name: 'Margin', kpi_type: 'composite' } as Kpi;
  mocks.kpis = [kpi];
  const wire = { kpi_id: kpi.id, value: '9007199254740993.0', goal: '9007199254740993.125', status: 1 };
  mocks.evaluateKpiBatch.mockResolvedValue([kpiForDisplay(wire)]);
  mocks.getInsertMode.mockResolvedValue('static');
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);
  const actions = mocks.kpiLibraryProps!;
  await act(async () => actions.onInsertKpi(kpi, 'value_only'));
  await act(async () => actions.onInsertKpiAsFormulas(kpi));
  await act(async () => actions.onInsertKpi(kpi, 'full_row'));
  await act(async () => actions.onInsertScorecard());
  expect(mocks.insertLiteral).not.toHaveBeenCalled();
  expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
  expect(mocks.insertKpiScorecard).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenCalledWith(expect.stringContaining(CELL_MESSAGES.precisionLoss), 'error');

  await act(async () => actions.onInsertKpi(kpi, 'status_only'));
  expect(mocks.insertLiteral).toHaveBeenCalledWith(1);
  mocks.evaluateKpiBatch.mockResolvedValue([kpiForDisplay({ ...wire, value: '42.125', goal: wire.value })]);
  await act(async () => actions.onInsertKpi(kpi, 'value_only'));
  expect(mocks.insertLiteral).toHaveBeenCalledWith(42.125);
  await act(async () => actions.onInsertKpiAsFormulas(kpi));
  expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
  mocks.evaluateKpiBatch.mockResolvedValue([kpiForDisplay({ ...wire, value: '42.125' })]);
  await act(async () => actions.onInsertKpiAsFormulas(kpi));
  expect(mocks.insertKpiFormulas).toHaveBeenCalledWith(
    expect.objectContaining({ id: kpi.id }), null, null, 'Tessallite', 9007199254740994, 42.125, true,
  );
});

it('tracks KPI selection separately from shared and independently added measures', () => {
  const plan = { id: 'plan', value_measure_id: 'meas-1', goal_measure_id: 'meas-2' } as Kpi;
  const prior = { id: 'prior', value_measure_id: 'meas-1' } as Kpi;
  mocks.kpis = [plan, prior];
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);
  const ids = () => mocks.zoneProps!.items.map(item => item.id);
  act(() => mocks.measureLibraryProps!.onAddToValues('meas-1'));
  expect(mocks.kpiLibraryProps!.selectedKpiIds).toEqual([]);
  act(() => mocks.kpiLibraryProps!.onAddKpiToValues(plan));
  expect(mocks.kpiLibraryProps!.selectedKpiIds).toEqual(['plan']);
  act(() => mocks.kpiLibraryProps!.onAddKpiToValues(prior));
  expect(ids()).toEqual(['meas-1', 'meas-2']);
  act(() => mocks.kpiLibraryProps!.onToggleKpi(plan));
  expect(mocks.kpiLibraryProps!.selectedKpiIds).toEqual(['prior']);
  act(() => mocks.kpiLibraryProps!.onToggleKpi(prior));
  expect(ids()).toEqual(['meas-1']);
  act(() => mocks.zoneProps!.onRemove('meas-1', 'values'));
  act(() => mocks.kpiLibraryProps!.onAddKpiToValues(prior));
  act(() => mocks.kpiLibraryProps!.onAddKpiToValues(plan));
  act(() => mocks.kpiLibraryProps!.onToggleKpi(prior));
  expect(ids()).toEqual(['meas-1', 'meas-2']);
  act(() => mocks.zoneProps!.onRemove('meas-1', 'values'));
  expect(mocks.kpiLibraryProps!.selectedKpiIds).toEqual([]);
  expect(ids()).toEqual([]);
});

describe('single-cell KPI dependencies', () => {
  const kpi = { id: 'plan', name: 'Sales "Plan"', display_name: 'Sales Plan', updated_at: '2026-01-01' } as Kpi;
  const scope = { factGroupId: 'g1', modelPersonas: { inventory: 'buyer' } };
  let excel: ReturnType<typeof installExcelShim>;

  beforeEach(() => {
    excel = installExcelShim();
    excel.workbook.select('Sheet1', 4, 1);
    mocks.useWorkbook = true;
    mocks.confirm.mockReset();
    const storage = new Map<string, string>();
    vi.stubGlobal('OfficeRuntime', { storage: {
      getItem: async (key: string) => storage.get(key) ?? null,
      setItem: async (key: string, value: string) => { storage.set(key, value); },
    } });
    excel.workbook.settings.set('tessallite_workbook_id', 'book-1');
    _resetWorkbookIdCache();
    render(<ReportBuilder {...props('model-a', 'persona-1')} scope={scope} />);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    excel.restore();
    vi.unstubAllGlobals();
    _resetWorkbookIdCache();
  });

  it.each(['trend', 'value', 'status'])('tracks the pinned %s cell even when selection moves during confirmation', async property => {
    const sheet = excel.workbook.sheet('Sheet1')!;
    const service = await vi.importActual<typeof import('../api/modelService')>('../api/modelService');
    mocks.reportKpiUsage.mockImplementationOnce(service.reportKpiUsage);
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({});
    sheet.setCell(4, 1, 'replace me');
    mocks.confirm.mockImplementationOnce(async () => {
      excel.workbook.select('Sheet1', 6, 3);
      return true;
    });
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, `${property}_only`));
    expect(sheet.getFormula(4, 1)).toBe(`=TESSALLITE.KPI("sales","Sales ""Plan""","${property}")`);
    const { entries } = await getEntityManifest();
    expect(entries).toEqual([expect.objectContaining({
      type: 'kpi', id: kpi.id, displayName: kpi.display_name, updatedAt: kpi.updated_at,
      workbookId: 'book-1', modelId: 'model-a', cellLocations: ['Sheet1!B5'],
    })]);
    expect(post).toHaveBeenCalledTimes(1);
    const [path, body] = post.mock.calls[0];
    const url = new URL(path, 'https://cleo:8080');
    expect(url.pathname).toBe('/api/v1/projects/proj-1/models/model-a/kpis/plan/usage');
    expect(url.searchParams.get('persona_id')).toBe('persona-1');
    expect(url.searchParams.get('fact_group_id')).toBe('g1');
    expect(url.searchParams.get('model_persona')).toBe('inventory:buyer');
    expect(body).toEqual({ cell_reference: 'Sheet1!B5', usage_type: 'excel_insert' });
    const { checkStaleEntities } = await vi.importActual<typeof import('../utils/workbookMetadata')>('../utils/workbookMetadata');
    expect(await checkStaleEntities([
      { id: kpi.id, type: 'kpi', certification_status: 'certified', updated_at: '2026-02-01' },
    ], 'model-a')).toMatchObject([{ entry: entries[0], reason: 'version_changed' }]);
  });

  it.each(['declined', 'busy', 'failed'])('records no dependency when a trend write is %s', async outcome => {
    const sheet = excel.workbook.sheet('Sheet1')!;
    if (outcome === 'declined') {
      sheet.setCell(4, 1, 'keep me');
      mocks.confirm.mockResolvedValueOnce(false);
    } else if (outcome === 'busy') {
      vi.spyOn(sheet, 'getRangeByIndexes').mockImplementationOnce(() => { throw new LockAcquireTimeoutError('Sheet1!B5'); });
    } else {
      vi.spyOn(sheet, 'setFormula').mockImplementationOnce(() => { throw new Error('Write failed'); });
    }
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'trend_only'));
    expect(sheet.getFormula(4, 1)).toBe('');
    expect((await getEntityManifest()).entries).toEqual([]);
    expect(mocks.reportKpiUsage).not.toHaveBeenCalled();
    if (outcome === 'declined') {
      expect(sheet.getCell(4, 1)).toBe('keep me');
      expect(mocks.showToast).not.toHaveBeenCalled();
    }
    if (outcome === 'busy') expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.excelBusy, 'info');
    if (outcome === 'failed') expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.kpiInsertionFailed, 'error');
  });

  const other = { id: 'cost', name: 'cost', display_name: 'Cost', updated_at: '2026-01-01' } as Kpi;
  const locations = async () => Object.fromEntries((await getEntityManifest()).entries.map(e => [e.id, e.cellLocations]));
  async function insertAt(row: number, target: Kpi) {
    excel.workbook.select('Sheet1', row, 1);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(target, 'trend_only'));
  }
  async function trackRowAnchor() {
    const actual = await vi.importActual<typeof import('../utils/workbookMetadata')>('../utils/workbookMetadata');
    await actual.trackEntityUsage('kpi', 'row', 'Row KPI', 'Sheet1!B5', undefined, undefined, 'model-a');
  }

  it('moves the overwritten cell to the replacing KPI and keeps every other dependency', async () => {
    mocks.confirm.mockResolvedValue(true);
    await insertAt(4, kpi);
    await insertAt(5, kpi);
    await trackRowAnchor();
    await insertAt(4, other);
    expect(excel.workbook.sheet('Sheet1')!.getFormula(4, 1)).toBe('=TESSALLITE.KPI("sales","cost","trend")');
    expect(await locations()).toEqual({ plan: ['Sheet1!B6'], row: ['Sheet1!B5'], cost: ['Sheet1!B5'] });
    const { checkStaleEntities } = await vi.importActual<typeof import('../utils/workbookMetadata')>('../utils/workbookMetadata');
    const stale = await checkStaleEntities([
      { id: kpi.id, type: 'kpi', certification_status: 'certified', updated_at: '2026-02-01' },
      { id: 'row', type: 'kpi', certification_status: 'certified' },
      { id: other.id, type: 'kpi', certification_status: 'certified', updated_at: other.updated_at },
    ], 'model-a');
    expect(stale.map(s => [s.entry.id, s.entry.cellLocations])).toEqual([['plan', ['Sheet1!B6']]]);
  });

  it('drops the live dependency a static value overwrites', async () => {
    mocks.confirm.mockResolvedValue(true);
    await insertAt(4, kpi);
    await insertAt(5, other);
    mocks.getInsertMode.mockResolvedValue('static');
    mocks.evaluateKpiBatch.mockResolvedValue([{ kpi_id: kpi.id, trend: 1 }]);
    await insertAt(5, kpi);
    expect(excel.workbook.sheet('Sheet1')!.getCell(5, 1)).toBe(1);
    expect(await locations()).toEqual({ plan: ['Sheet1!B5'] });
    await insertAt(4, kpi);
    expect(await locations()).toEqual({});
  });

  it.each(['declined', 'busy', 'failed'])('keeps the overwritten dependency when the replacement is %s', async outcome => {
    await insertAt(4, kpi);
    const sheet = excel.workbook.sheet('Sheet1')!;
    mocks.confirm.mockResolvedValueOnce(outcome !== 'declined');
    if (outcome === 'busy') {
      vi.spyOn(sheet, 'getRangeByIndexes').mockImplementationOnce(() => { throw new LockAcquireTimeoutError('Sheet1!B5'); });
    } else if (outcome === 'failed') {
      vi.spyOn(sheet, 'setFormula').mockImplementationOnce(() => { throw new Error('Write failed'); });
    }
    await insertAt(4, other);
    expect(sheet.getFormula(4, 1)).toBe('=TESSALLITE.KPI("sales","Sales ""Plan""","trend")');
    expect(await locations()).toEqual({ plan: ['Sheet1!B5'] });
  });

  it.each([1, 0, -1, null] as const)('writes static trend code %s without a dependency', async (trend) => {
    mocks.getInsertMode.mockResolvedValue('static');
    mocks.evaluateKpiBatch.mockResolvedValue([{ kpi_id: kpi.id, trend, trend_label: trend === null ? 'Insufficient Data' : null }]);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'trend_only'));
    const sheet = excel.workbook.sheet('Sheet1')!;
    if (trend === null) {
      expect(sheet.getFormula(4, 1)).toBe('=NA()');
      expect(sheet.getCell(4, 1)).toBe('');
      const formatWrite = excel.workbook.ops('range.numberFormat').at(-1);
      expect(formatWrite?.detail).toMatchObject({ formats: ['General'] });
    } else {
      expect(sheet.getCell(4, 1)).toBe(trend);
      expect(typeof sheet.getCell(4, 1)).toBe('number');
      expect(sheet.getFormula(4, 1)).toBe('');
    }
    expect((await getEntityManifest()).entries).toEqual([]);
    expect(mocks.reportKpiUsage).not.toHaveBeenCalled();
  });

  it('replaces a live trend formula with a native NA error and drops the live dependency when static trend is unavailable', async () => {
    mocks.confirm.mockResolvedValue(true);
    await insertAt(4, kpi);
    expect(await locations()).toEqual({ plan: ['Sheet1!B5'] });
    mocks.getInsertMode.mockResolvedValue('static');
    mocks.evaluateKpiBatch.mockResolvedValue([{ kpi_id: kpi.id, trend: null, trend_label: 'Insufficient Data' }]);
    await insertAt(4, kpi);
    const sheet = excel.workbook.sheet('Sheet1')!;
    expect(sheet.getFormula(4, 1)).toBe('=NA()');
    expect(sheet.getCell(4, 1)).toBe('');
    expect(await locations()).toEqual({});
  });

  it('writes literal #N/A for missing static value and status while emitting native NA only for missing trend', async () => {
    mocks.getInsertMode.mockResolvedValue('static');
    mocks.evaluateKpiBatch.mockResolvedValue([{
      kpi_id: kpi.id,
      value: null,
      goal: null,
      status: null,
      trend: null,
      trend_label: 'Insufficient Data',
      withheld: false,
      evaluation_failed: false,
      row_security_restricted: false,
    }]);
    const sheet = excel.workbook.sheet('Sheet1')!;

    excel.workbook.select('Sheet1', 1, 1);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'value_only'));
    excel.workbook.select('Sheet1', 1, 2);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'status_only'));
    excel.workbook.select('Sheet1', 1, 3);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'trend_only'));

    expect(sheet.getCell(1, 1)).toBe('#N/A');
    expect(sheet.getFormula(1, 1)).toBe('');
    expect(sheet.getCell(1, 2)).toBe('#N/A');
    expect(sheet.getFormula(1, 2)).toBe('');
    expect(sheet.getCell(1, 3)).toBe('');
    expect(sheet.getFormula(1, 3)).toBe('=NA()');

    const formatOps = excel.workbook.ops('range.numberFormat').map(op => op.detail);
    expect(formatOps).toEqual(expect.arrayContaining([
      { sheet: 'Sheet1', address: 'B2', formats: ['@'] },
      { sheet: 'Sheet1', address: 'C2', formats: ['@'] },
      { sheet: 'Sheet1', address: 'D2', formats: ['General'] },
    ]));
    expect((await getEntityManifest()).entries).toEqual([]);
    expect(mocks.reportKpiUsage).not.toHaveBeenCalled();

    mocks.evaluateKpiBatch.mockResolvedValue([{
      kpi_id: kpi.id,
      value: 0,
      goal: null,
      status: -1,
      trend: 0,
      withheld: false,
      evaluation_failed: false,
      row_security_restricted: false,
    }]);
    excel.workbook.select('Sheet1', 2, 1);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'value_only'));
    excel.workbook.select('Sheet1', 2, 2);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'status_only'));
    excel.workbook.select('Sheet1', 2, 3);
    await act(async () => mocks.kpiLibraryProps!.onInsertKpi(kpi, 'trend_only'));

    expect(sheet.getCell(2, 1)).toBe(0);
    expect(sheet.getFormula(2, 1)).toBe('');
    expect(sheet.getCell(2, 2)).toBe(-1);
    expect(sheet.getFormula(2, 2)).toBe('');
    expect(sheet.getCell(2, 3)).toBe(0);
    expect(sheet.getFormula(2, 3)).toBe('');
    expect((await getEntityManifest()).entries).toEqual([]);
  });
});

it('refuses failed, withheld static and composite KPI inserts and the whole mixed scorecard', async () => {
  const normal = { id: 'normal', name: 'Revenue', value_measure_id: 'meas-1' } as Kpi;
  const composite = { id: 'composite', name: 'Margin', kpi_type: 'composite' } as Kpi;
  mocks.kpis = [normal, composite];
  mocks.evaluateKpiBatch.mockImplementation(async (_project, _model, ids: string[]) => ids.map(kpi_id => ({
    kpi_id, value: 25, goal: 100, status: 1, evaluation_failed: true, evaluation_failure_reason: 'Target query failed',
  })));
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);
  const actions = mocks.kpiLibraryProps!;

  mocks.getInsertMode.mockResolvedValue('static');
  await act(async () => actions.onInsertKpi(normal, 'value_only'));
  await act(async () => actions.onInsertKpiAsFormulas(composite));
  await act(async () => actions.onInsertKpi(composite, 'full_row'));
  expect(mocks.insertLiteral).not.toHaveBeenCalled();
  expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenCalledTimes(3);

  mocks.evaluateKpiBatch.mockResolvedValue([
    { kpi_id: normal.id, value: 4, goal: 10, status: 0 },
    { kpi_id: composite.id, value: 25, evaluation_failed: true, evaluation_failure_reason: 'A composite input failed' },
  ]);
  await act(async () => actions.onInsertScorecard());
  expect(mocks.insertKpiScorecard).not.toHaveBeenCalled();
  expect(mocks.reportKpiUsage).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenLastCalledWith(expect.stringContaining('A composite input failed'), 'error');

  mocks.evaluateKpiBatch.mockResolvedValue([
    { kpi_id: normal.id, value: 4, goal: 10, status: 0, withheld: false, evaluation_failed: false },
    { kpi_id: composite.id, value: null, goal: null, status: null, trend: null, withheld: true, evaluation_failed: false },
  ]);
  await act(async () => actions.onInsertScorecard());
  expect(mocks.insertKpiScorecard).not.toHaveBeenCalled();
  expect(mocks.reportKpiUsage).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenLastCalledWith(
    expect.stringContaining(strings.kpiCard.unavailable),
    'error',
  );

  mocks.evaluateKpiBatch.mockResolvedValue([
    { kpi_id: normal.id, value: null, goal: null, status: null, trend: null, withheld: true, evaluation_failed: false },
  ]);
  await act(async () => actions.onInsertKpi(normal, 'value_only'));
  expect(mocks.insertLiteral).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenLastCalledWith(
    expect.stringContaining(strings.kpiCard.unavailable),
    'error',
  );

  mocks.evaluateKpiBatch.mockResolvedValue([{ kpi_id: normal.id, value: null, goal: null, status: null, withheld: false }]);
  await act(async () => actions.onInsertKpi(normal, 'value_only'));
  expect(mocks.insertLiteral).toHaveBeenCalledWith('#N/A');
});

it('reports a formula insert as usage under the persona and scope it was inserted with', async () => {
  const kpi = { id: 'kpi-1', name: 'Revenue', value_measure_id: 'meas-1' } as Kpi;
  const namedSet = { id: 'set-1', name: 'Top regions', expression: '' } as NamedSet;
  const scope = { factGroupId: 'g1', modelPersonas: { inventory: 'buyer' } };
  const excel = installExcelShim();
  try {
    render(<ReportBuilder {...props('model-a', 'persona-2')} scope={scope} />);
    const wizard = mocks.connWizardProps!;
    expect(await recordNativeConnection(nativeConnectionTarget(wizard.serverUrl, wizard.catalog, wizard.scope))).toBe(true);

    await act(async () => mocks.namedSetLibraryProps!.onInsertAsFormulas(namedSet, 3));
    await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));

    const usage = { cell_reference: 'Sheet1!A1', usage_type: 'excel_insert' };
    expect(mocks.reportNamedSetUsage).toHaveBeenCalledWith('proj-1', 'model-a', 'set-1', usage, 'persona-2', scope);
    expect(mocks.reportKpiUsage).toHaveBeenCalledWith('proj-1', 'model-a', 'kpi-1', usage, 'persona-2', scope);
  } finally {
    excel.restore();
  }
});

// Guards Bug-16008, Bug-16116 and Bug-16770 at the worksheet boundary.
it.each(['Sales', 'revenue'])('keeps typed coordinates and measure values on insert and refresh with the measure caption %s', async measureTitle => {
  const excel = installExcelShim();
  mocks.useWorkbook = true;
  const amountId = '5d207487-7b8b-47b2-8f67-b37c96b84e28';
  const data = [
    { product: null, region: '', revenue: 42 },
    { product: '', region: null, revenue: 0 },
    { product: '(null)', region: '(empty)', revenue: -8 },
    { product: '\\(null)', region: '(blank)', revenue: 5 },
  ];
  const response = (rows: typeof data) => ({
    query: { persona_id: null, deployed_version_id: 'v1', filters: [] },
    data: rows, complete: true,
    annotation: {
      dimensions: { product: { title: 'revenue', type: 'text' }, region: { title: 'Region', type: 'text' } },
      measures: { revenue: { title: measureTitle, type: 'sum', id: amountId } },
    },
  });
  mocks.executeQuery.mockResolvedValueOnce(response(data)).mockResolvedValueOnce(response([...data].reverse()));
  const checkCoordinates = async (expectedRows: typeof data) => {
    const sheet = excel.workbook.sheet('Sheet1')!;
    expect(expectedRows.map((_, index) => sheet.getCell(index + 1, 2))).toEqual(expectedRows.map(row => row.revenue));
    for (const [index, row] of expectedRows.entries()) {
      const context = await resolveCellContext(`Sheet1!C${index + 2}`, row.revenue, '');
      expect(context.measureId).toBe(amountId);
      expect(context.unavailableReason).toBeUndefined();
      expect(context.groupingLevels).toEqual([
        { column: 'product', op: row.product === null ? 'is_null' : 'eq', value: row.product },
        { column: 'region', op: row.region === null ? 'is_null' : 'eq', value: row.region },
      ]);
    }
  };
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('product');
      mocks.dimensionLibraryProps!.onAddToRows('region');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertTable(); });
    await checkCoordinates(data);

    const refreshed = await refreshTables('activeSheet');
    expect(refreshed.refreshed).toHaveLength(1);
    await checkCoordinates([...data].reverse());
  } finally {
    excel.restore();
  }
});

it('gives NULL, empty, literal and case-variant members their own local PivotTable items', async () => {
  const excel = installExcelShim();
  mocks.useWorkbook = true;
  mocks.executeQuery.mockResolvedValueOnce({
    data: [
      { product: null, revenue: 42 }, { product: '', revenue: 0 }, { product: '(null)', revenue: -8 },
      { product: 'bike', revenue: 5 }, { product: 'Bike', revenue: 6 },
    ],
    complete: true,
    annotation: {
      dimensions: { product: { title: 'Product', type: 'text' } },
      measures: { revenue: { title: 'Revenue', type: 'sum', format: 'currency', worksheet_format: '0.0" kEUR"' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('product');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertLocalPivot(); });
    expect(excel.workbook.allTables().find(table => table.sheet.name === 'Pivot Data')?.bodyRows).toEqual([
      ['(null)', 42], ['(empty)', 0], ['\\(null)', -8], ['bike (2)', 5], ['Bike', 6],
    ]);
    // Bug-19597: the PivotTable's value field takes the measure's declared format.
    expect(excel.workbook.allPivotTables()[0].dataHierarchies.values[0].numberFormat).toBe('0.0" kEUR"');
  } finally {
    excel.restore();
  }
});

it('keeps action buttons fixed while refresh details and the field library have separate scroll areas', () => {
  render(<ReportBuilder {...props('model-a', null)} />);
  const actions = screen.getByTestId('report-actions');
  const library = screen.getByTestId('field-library-scroll');
  expect(actions.contains(screen.getByTestId('zone-actions'))).toBe(true);
  const details = screen.getByTestId('refresh-details');
  expect(actions.contains(details)).toBe(false);
  expect(library.contains(actions)).toBe(false);
  expect(actions.parentElement).toBe(library.parentElement);
  expect(details.parentElement).toBe(library.parentElement);
  expect(getComputedStyle(library).overflowY).toBe('auto');
});

it('passes only effective filter dimensions from the mounted builder to compatibility', async () => {
  render(<ReportBuilder {...props('model-a', null)} />);
  await waitFor(() => expect(mocks.dimensionLibraryProps).not.toBeNull());
  act(() => mocks.measureLibraryProps!.onAddToValues('meas-1'));
  act(() => mocks.dimensionLibraryProps!.onAddToFilter('product'));
  expect(mocks.compatibility.mock.lastCall?.[7]).toEqual([]);
  act(() => mocks.zoneProps!.onUpdateFilter('product', 'equals', ['Bike']));
  expect(mocks.compatibility.mock.lastCall?.[7]).toEqual(['product']);
});

function installChartWorkbook() {
  const excel = installExcelShim();
  // Date-typed backing columns are written as serials anchored on Excel's DATE(2000, 1, 1).
  Object.assign(excel.workbook, { functions: { date: () => ({ load() {}, value: 36526 }) } });
  mocks.useWorkbook = true;
  const chart = { title: { text: '' }, setPosition: vi.fn() };
  const addChart = vi.fn(() => chart);
  const addSheet = excel.workbook.worksheets.add.bind(excel.workbook.worksheets);
  const addChartSheet = vi.spyOn(excel.workbook.worksheets, 'add').mockImplementation(name =>
    Object.assign(addSheet(name), { charts: { add: addChart } }),
  );
  return { excel, chart, addChart, addChartSheet };
}

it('charts a complete Top N, discloses the partial population, and clears the cap when the layout changes', async () => {
  const { excel, chart, addChart } = installChartWorkbook();
  const topTemplate = REPORT_TEMPLATES.find(template => template.id === 'top-n')!;
  const data = Array.from({ length: topTemplate.topN! }, (_, i) => ({
    product: String(i).padStart(4, '0'), revenue: 100 - i,
  }));
  const annotation = {
    measures: { revenue: { title: 'Revenue', type: 'sum' } },
    dimensions: { product: { title: 'Product', type: 'text' } },
  };
  const response = {
    data, annotation, has_more: true, complete: false,
    result_meta: {
      version: 1, result_id: 'top-result', completeness: 'complete', overflow: false,
      reasons: [], rows_returned: data.length, effective_row_limit: data.length,
      limit_source: 'user_requested', user_requested_limit: data.length,
      total_rows: data.length, total_rows_lower_bound: data.length,
    },
  };
  mocks.executeQuery.mockResolvedValueOnce(response).mockResolvedValueOnce(response)
    .mockResolvedValue({
      annotation, data: [...data, { product: 'Extra product', revenue: 1 }],
      has_more: false, complete: true,
    });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    // The library's search does not hide the measures from a template.
    fireEvent.change(screen.getByPlaceholderText(strings.reportBuilder.searchFields), { target: { value: 'no such field' } });
    await waitFor(() => expect(mocks.measureLibraryProps!.measures).toEqual([]));
    act(() => mocks.selectTemplate!(topTemplate));
    const limitLabel = `Top ${data.length} row limit`;
    await act(async () => { await mocks.zoneProps!.onInsertTable(); });
    expect(mocks.executeQuery.mock.calls[0][0]).toMatchObject({
      limit: data.length, limitIsUserRequested: true, order: { revenue: 'desc' },
    });
    const sheet = excel.workbook.allTables()[0].sheet;
    expect(sheet.getCell(data.length + 1, 0)).toMatch('PARTIAL DATA');
    expect(sheet.getCell(data.length + 1, 0)).toMatch(limitLabel);

    const refreshed = await refreshTables('activeSheet');
    expect(refreshed.refreshed).toEqual([excel.workbook.allTables()[0].nameUnchecked]);
    expect(sheet.getCell(data.length + 1, 0)).toMatch('PARTIAL DATA');

    mocks.executeQuery.mockResolvedValueOnce(response)
      .mockResolvedValueOnce({
        ...response, data: data.slice(0, 2),
        result_meta: { ...response.result_meta, completeness: 'partial', overflow: true, rows_returned: 2 },
      })
      .mockResolvedValueOnce({ ...response, annotation: undefined });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });
    expect(addChart).toHaveBeenCalledOnce();
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });
    expect(addChart).toHaveBeenCalledOnce();
    expect(chart.title.text).toContain(limitLabel);
    const chartTable = excel.workbook.allTables()[1];
    expect(chartTable.bodyRows).toEqual(data.map(row => [row.product, row.revenue]));
    const provenance = chartTable.sheet.getCell(data.length + 1, 0);
    expect(provenance).toContain('PARTIAL DATA');
    expect(provenance).toContain(limitLabel);
    expect(provenance).toContain('Model: Sales Model');
    expect(provenance).toContain('Sorted by: revenue desc');
    expect(await getTableMetadata("'Chart Data'!A1:B" + (data.length + 1), { bypassCache: true }))
      .toMatchObject({ resultCompleteness: 'partial', resultId: 'top-result' });
    expect(chartTable.sheet.getCell(data.length + 4, 0)).toBe(data[0].product);
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });
    expect(addChart).toHaveBeenCalledOnce();

    mocks.executeQuery.mockResolvedValueOnce(response);
    await act(async () => { await mocks.zoneProps!.onInsertLocalPivot(); });
    expect(excel.workbook.allPivotTables()).toHaveLength(0);

    act(() => {
      mocks.zoneProps!.onRemove('product', 'rows');
      mocks.dimensionLibraryProps!.onAddToRows('product');
    });
    await act(async () => { await mocks.zoneProps!.onInsertTable(); });
    expect(mocks.executeQuery).toHaveBeenCalledTimes(7);
    expect(mocks.executeQuery.mock.lastCall?.[0].limit).toBeUndefined();

    act(() => mocks.selectTemplate!(topTemplate));
    fireEvent.keyUp(screen.getByRole('button', { name: limitLabel }), { key: 'Delete' });
    await act(async () => { await mocks.zoneProps!.onInsertTable(); });
    expect(mocks.executeQuery).toHaveBeenCalledTimes(8);
    expect(mocks.executeQuery.mock.lastCall?.[0].limit).toBeUndefined();
  } finally {
    excel.restore();
  }
});

it.each([
  { select: 'direction', option: 'Ascending', order: { revenue: 'asc' } },
  { select: 'field', option: 'Product', order: { product: 'desc' } },
])('removes the ranking and cap after changing the sort $select', async ({ select, option, order }) => {
  const { excel, chart, addChart } = installChartWorkbook();
  const topTemplate = REPORT_TEMPLATES.find(template => template.id === 'top-n')!;
  const data = Array.from({ length: topTemplate.topN! + 1 }, (_, index) => ({
    product: `Product ${index}`, revenue: index,
  }));
  mocks.executeQuery.mockResolvedValue({
    data, complete: true,
    annotation: {
      dimensions: { product: { title: 'Product', type: 'text' } },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => mocks.selectTemplate!(topTemplate));
    const limitLabel = `Top ${topTemplate.topN} row limit`;
    expect(screen.queryByText(limitLabel)).not.toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Sort by' }));
    fireEvent.mouseDown(screen.getByRole('combobox', { name: select === 'field' ? 'Sort by' : 'Sort direction' }));
    fireEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: option }));
    expect(screen.queryByText(limitLabel)).toBeNull();

    await act(async () => { await mocks.zoneProps!.onInsertChart(); });
    const query = mocks.executeQuery.mock.lastCall?.[0];
    expect(query.order).toEqual(order);
    expect(query.limit).toBeUndefined();
    expect(addChart).toHaveBeenCalledOnce();
    expect(chart.title.text).toBe('Revenue');
    expect(excel.workbook.allTables()[0].bodyRows).toHaveLength(data.length);
  } finally {
    excel.restore();
  }
});

it.each([false, true])('preserves member captions on both ranked axes and in the backing table (reverse ranking: %s)', async reverse => {
  const { excel, addChart } = installChartWorkbook();
  const members = [
    { product: null, region: null },
    { product: null, region: '' },
    { product: '', region: null },
    { product: '', region: '' },
    { product: '(null)', region: '(empty)' },
    { product: '(empty)', region: '(NULL)' },
    { product: '\\(null)', region: '' },
  ];
  const captions = [
    ['(null)', '(null)'],
    ['(null)', '(empty)'],
    ['(empty)', '(null)'],
    ['(empty)', '(empty)'],
    ['\\(null)', '\\(empty)'],
    ['\\(empty)', '\\(NULL)'],
    ['\\\\(null)', '(empty)'],
  ];
  if (reverse) {
    members.reverse();
    captions.reverse();
  }
  const data = members.map((member, i) => ({ ...member, revenue: 70 - i * 10 }));
  const expectedRows = captions.map(([product, region], i) => [product, region, data[i].revenue]);
  mocks.executeQuery.mockResolvedValue({
    data, complete: true,
    annotation: {
      dimensions: { product: { title: 'Product', type: 'text' }, region: { title: 'Region', type: 'text' } },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => mocks.selectTemplate!(REPORT_TEMPLATES.find(template => template.id === 'top-n')!));
    act(() => mocks.dimensionLibraryProps!.onAddToColumns('region'));
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    expect(addChart).toHaveBeenCalledOnce();
    const chartTable = excel.workbook.allTables()[0];
    expect(chartTable.bodyRows).toEqual(expectedRows);
    const [[axis, ...series], ...points] = chartTable.sheet.getRangeByIndexes(data.length + 3, 0, 6, 5).values;
    expect(axis).toBe('Product');
    expect(series).toEqual([...new Set(captions.map(([, region]) => region))]);
    expect(points.map(([product]) => product)).toEqual([...new Set(captions.map(([product]) => product))]);
    const plotted = points.flatMap(([product, ...values]) =>
      values.flatMap((value, i) => value === '' ? [] : [[product, series[i], value]]),
    );
    expect(plotted).toHaveLength(expectedRows.length);
    expect(plotted).toEqual(expect.arrayContaining(expectedRows));
  } finally {
    excel.restore();
  }
});

it.each([false, true])('keeps ranked tuple captions attached to their members (reverse ranking: %s)', async reverse => {
  const { excel, addChart } = installChartWorkbook();
  const data = [
    { product: null, region: 'North', channel: 'Online', revenue: 60 },
    { product: '(null)', region: 'North', channel: 'Online', revenue: 50 },
    { product: '', region: 'North', channel: 'Online', revenue: 40 },
    { product: '(empty)', region: 'North', channel: 'Online', revenue: 30 },
    { product: 'A / B', region: 'C', channel: 'Online', revenue: 20 },
    { product: 'A', region: 'B / C', channel: 'Online', revenue: 10 },
  ];
  const captions = [
    '(null) / North / Online',
    '\\(null) / North / Online',
    '(empty) / North / Online',
    '\\(empty) / North / Online',
    'A / B / C / Online',
    'A / B / C / Online (2)',
  ];
  if (reverse) {
    data.reverse().forEach(row => { row.revenue = 70 - row.revenue; });
    captions.reverse();
  }
  mocks.executeQuery.mockResolvedValue({
    data, complete: true,
    annotation: {
      dimensions: {
        product: { title: 'Product', type: 'text' },
        region: { title: 'Region', type: 'text' },
        channel: { title: 'Channel', type: 'text' },
      },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => mocks.selectTemplate!(REPORT_TEMPLATES.find(template => template.id === 'top-n')!));
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('region');
      mocks.dimensionLibraryProps!.onAddToColumns('channel');
    });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    expect(addChart).toHaveBeenCalledOnce();
    const [chartTable] = excel.workbook.allTables();
    expect(chartTable.sheet.getRangeByIndexes(data.length + 3, 0, 7, 2).values).toEqual([
      ['Category', 'Revenue'],
      ...captions.map((caption, i) => [caption, data[i].revenue]),
    ]);
  } finally {
    excel.restore();
  }
});

it.each([false, true])('keeps NULL, empty and whitespace-distinct members as separate points of an unranked two-dimension chart (reverse: %s)', async reverse => {
  const { excel, addChart } = installChartWorkbook();
  const data = [
    { product: null, region: 'X', revenue: 1 }, { product: '', region: 'X', revenue: 2 },
    { product: 'A', region: 'Y', revenue: 3 }, { product: ' A', region: 'Y', revenue: 4 },
    { product: '2024-01-01', region: 'Y', revenue: 5 }, { product: '2024-01-01 00:00:00', region: 'Y', revenue: 6 },
  ];
  const expected = [
    ['(null)', 1, ''], ['(empty)', 2, ''], ['A', '', 3], [' A', '', 4],
    ['2024-01-01', '', 5], ['2024-01-01 00:00:00', '', 6],
  ];
  if (reverse) {
    data.reverse();
    expected.reverse();
  }
  mocks.executeQuery.mockResolvedValue({
    data, complete: true,
    annotation: {
      dimensions: { product: { title: 'Product', type: 'text' }, region: { title: 'Region', type: 'text' } },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('product');
      mocks.dimensionLibraryProps!.onAddToRows('region');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    expect(addChart).toHaveBeenCalledOnce();
    // Series follow first appearance, so the reversed result lists Y first.
    expect(excel.workbook.allTables()[0].sheet.getRangeByIndexes(data.length + 3, 0, 7, 3).values).toEqual(reverse
      ? [['Product', 'Y', 'X'], ...expected.map(([product, x, y]) => [product, y, x])]
      : [['Product', 'X', 'Y'], ...expected]);
  } finally {
    excel.restore();
  }
});

it('charts every Columns member with signed measure values and keeps numeric-looking row members as categories', async () => {
  const { excel, addChart } = installChartWorkbook();
  const data = [
    { region: 'North', channel: 'Online', revenue: 100 }, { region: 'North', channel: 'Store', revenue: -120 },
    { region: '2024', channel: 'Online', revenue: -80 }, { region: '2024', channel: 'Store', revenue: 0 },
  ];
  mocks.executeQuery.mockResolvedValue({
    data, complete: true,
    annotation: {
      dimensions: { region: { title: 'Region', type: 'text' }, channel: { title: 'Channel', type: 'text' } },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    await waitFor(() => expect(mocks.dimensionLibraryProps).not.toBeNull());
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('region');
      mocks.dimensionLibraryProps!.onAddToColumns('channel');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    expect(addChart).toHaveBeenCalledOnce();
    expect(addChart).toHaveBeenCalledWith(
      Excel.ChartType.columnClustered,
      expect.objectContaining({ startRow: 5, startCol: 0, rowCount: 3, colCount: 3 }),
      Excel.ChartSeriesBy.columns,
    );
    const [crossTab] = excel.workbook.allTables();
    expect(crossTab.bodyRows).toEqual([['North', 100, -120], ['2024', -80, 0]]);
    expect(crossTab.sheet.getRangeByIndexes(5, 0, 3, 3).values).toEqual([
      ['Category', 'Online', 'Store'],
      ['North', 100, -120],
      ['2024', -80, 0],
    ]);
  } finally {
    excel.restore();
  }
});

it.each([false, true])('keeps one year series with two Rows fields (time dimension: %s)', async useTimeDimension => {
  const { excel, addChart } = installChartWorkbook();
  const field = useTimeDimension ? 'order_date' : 'region';
  const first = useTimeDimension ? '2025-01-01' : 'North';
  const second = useTimeDimension ? '2025-02-01' : 'South';
  mocks.executeQuery.mockResolvedValue({
    data: [
      { [field]: first, product: 'A', year: 2025, revenue: 100 },
      { [field]: first, product: 'B', year: 2025, revenue: 120 },
      { [field]: second, product: 'A', year: 2025, revenue: 90 },
    ],
    complete: true,
    annotation: {
      dimensions: {
        [field]: { title: useTimeDimension ? 'Order date' : 'Region', type: useTimeDimension ? 'date' : 'text' },
        product: { title: 'Product', type: 'text' }, year: { title: 'Year', type: 'integer' },
      },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows(useTimeDimension ? 'ordered' : 'region');
      mocks.dimensionLibraryProps!.onAddToRows('product');
      mocks.dimensionLibraryProps!.onAddToColumns('year');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    expect(addChart).toHaveBeenCalledOnce();
    const [crossTab] = excel.workbook.allTables();
    expect(crossTab.sheet.getRangeByIndexes(6, 0, 4, 2).values).toEqual([
      ['Category', '2025'], [`${first} / A`, 100], [`${first} / B`, 120], [`${second} / A`, 90],
    ]);
  } finally {
    excel.restore();
  }
});

it('charts Columns members with a synthetic category when Rows is empty', async () => {
  const { excel, addChart } = installChartWorkbook();
  mocks.executeQuery.mockResolvedValue({
    data: [{ year: 2025, revenue: 100 }, { year: 2026, revenue: 120 }],
    complete: true,
    annotation: {
      dimensions: { year: { title: 'Year', type: 'integer' } },
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => {
      mocks.dimensionLibraryProps!.onAddToColumns('year');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    expect(addChart).toHaveBeenCalledOnce();
    const [crossTab] = excel.workbook.allTables();
    expect(crossTab.sheet.getRangeByIndexes(4, 0, 2, 3).values).toEqual([
      ['Category', '2025', '2026'], ['Result', 100, 120],
    ]);
  } finally {
    excel.restore();
  }
});

it.each([
  { memberCount: 255, twoMeasures: false, flat: false },
  { memberCount: 256, twoMeasures: false, flat: false },
  { memberCount: 128, twoMeasures: true, flat: false },
  { memberCount: 256, twoMeasures: false, flat: true },
])('checks native chart capacity with $memberCount members (two measures: $twoMeasures, flat: $flat)', async ({ memberCount, twoMeasures, flat }) => {
  const { excel, addChart, addChartSheet } = installChartWorkbook();
  const data = Array.from({ length: memberCount }, (_, i) => ({
    region: flat ? `Region ${i + 1}` : 'North', product: `P${i + 1}`, revenue: i + 1,
    ...(twoMeasures ? { cost: 1_000 + i } : {}),
  }));
  const crossTabOrder = flat ? data : [...data].sort((a, b) =>
    a.product < b.product ? -1 : a.product > b.product ? 1 : 0);
  const expectedSeries = crossTabOrder.flatMap(({ product }) =>
    twoMeasures ? [`${product} — Revenue`, `${product} — Cost`] : [product]);
  const expectedValues = crossTabOrder.flatMap(({ revenue, cost }) =>
    cost === undefined ? [revenue] : [revenue, cost]);
  mocks.executeQuery.mockResolvedValue({
    data, complete: true,
    annotation: {
      dimensions: { region: { title: 'Region', type: 'text' }, product: { title: 'Product', type: 'text' } },
      measures: {
        revenue: { title: 'Revenue', type: 'sum' },
        ...(twoMeasures ? { cost: { title: 'Cost', type: 'sum' } } : {}),
      },
    },
  });
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('region');
      if (flat) mocks.dimensionLibraryProps!.onAddToRows('product');
      else mocks.dimensionLibraryProps!.onAddToColumns('product');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
      if (twoMeasures) mocks.measureLibraryProps!.onAddToValues('meas-2');
    });
    await act(async () => { await mocks.zoneProps!.onInsertChart(); });

    if (memberCount === 255) {
      expect(addChart).toHaveBeenCalledOnce();
      expect(addChart).toHaveBeenCalledWith(
        Excel.ChartType.columnClustered,
        expect.objectContaining({ startRow: 4, startCol: 0, rowCount: 2, colCount: 256 }),
        Excel.ChartSeriesBy.columns,
      );
      const [crossTab] = excel.workbook.allTables();
      expect(crossTab.sheet.getRangeByIndexes(4, 0, 2, 256).values).toEqual([
        ['Category', ...expectedSeries], ['North', ...expectedValues],
      ]);
      return;
    }

    expect(mocks.showToast).toHaveBeenCalledWith(expect.stringMatching(/256 series.*255 per chart.*table/i), 'warning');
    expect(addChartSheet).not.toHaveBeenCalled();
    expect(addChart).not.toHaveBeenCalled();
    expect(excel.workbook.allTables()).toHaveLength(0);
    expect(excel.workbook.ops('range.values')).toHaveLength(0);

    await act(async () => { await mocks.zoneProps!.onInsertTable(); });
    const [table] = excel.workbook.allTables();
    if (flat) {
      expect(table.sheet.getRangeByIndexes(0, 0, data.length + 1, 3).values).toEqual([
        ['Region', 'Product', 'Revenue'],
        ...data.map(({ region, product, revenue }) => [region, product, revenue]),
      ]);
    } else {
      expect(table.sheet.getRangeByIndexes(0, 0, 2, 257).values).toEqual([
        ['Region', ...expectedSeries], ['North', ...expectedValues],
      ]);
    }
  } finally {
    excel.restore();
  }
});

it('passes the declared column dimension type so exact large integer cross-tab columns stay numeric', async () => {
  mocks.executeQuery.mockResolvedValue({
    data: [
      { region: 'A', year: 2, revenue: 20 },
      { region: 'A', year: '9007199254740993', revenue: 90 },
      { region: 'A', year: '10000000000000000', revenue: 100 },
      { region: 'A', year: null, revenue: 1 },
    ],
    annotation: {
      measures: { revenue: { title: 'Revenue', type: 'sum' } },
      dimensions: { region: { title: 'Region', type: 'text' }, year: { title: 'Year', type: 'bigint' } },
    },
  });
  mocks.insertTable.mockResolvedValue({ address: 'Sheet1!A1:E2' });
  render(<ReportBuilder {...props('model-a', null)} />);
  await waitFor(() => expect(mocks.dimensionLibraryProps).not.toBeNull());
  act(() => {
    mocks.dimensionLibraryProps!.onAddToRows('region');
    mocks.dimensionLibraryProps!.onAddToColumns('year');
    mocks.measureLibraryProps!.onAddToValues('meas-1');
  });

  await act(async () => { await mocks.zoneProps!.onInsertTable(); });

  expect(mocks.insertTable).toHaveBeenCalledWith(
    ['Region', '2', '9007199254740993', '10000000000000000', '(null)'],
    [['A', 20, 90, 100, 1]],
    { useActiveCell: true },
    expect.any(Object),
  );
});

it('keeps date and decimal row types aligned and the measure format when posting dates become cross-tab headers', async () => {
  mocks.executeQuery.mockResolvedValue({
    query: { persona_id: 'persona-2' },
    data: [{ order_date: '2024-01-01', product: '12.50', posting_date: '2024-01-02', revenue: 42 }],
    annotation: {
      measures: { revenue: { title: 'Revenue', type: 'sum', format: 'currency' } },
      dimensions: {
        order_date: { title: 'Order date', type: 'DATE' },
        product: { title: 'Product', type: 'NUMERIC(18, 2)' },
        posting_date: { title: 'Posting date', type: 'DATE' },
      },
    },
  });
  mocks.insertTable.mockResolvedValue({ address: 'Sheet1!A1:C2' });
  render(<ReportBuilder {...props('model-a', null)} />);
  await waitFor(() => expect(mocks.dimensionLibraryProps).not.toBeNull());
  act(() => {
    mocks.dimensionLibraryProps!.onAddToRows('ordered');
    mocks.dimensionLibraryProps!.onAddToRows('product');
    mocks.dimensionLibraryProps!.onAddToColumns('posted');
    mocks.measureLibraryProps!.onAddToValues('meas-1');
  });

  await act(async () => { await mocks.zoneProps!.onInsertTable(); });

  expect(mocks.insertTable).toHaveBeenCalledWith(
    ['Order date', 'Product', '2024-01-02'],
    [['2024-01-01', '12.50', 42]],
    { useActiveCell: true },
    expect.objectContaining({ columnTypes: ['date', 'numeric'], formatTokens: { '2024-01-02': 'currency' },
      // The pane selected no persona; the service answered under this one.
      personaId: 'persona-2', personaLabel: 'Regional Manager' }),
  );
});

it('refreshes an inserted composed table when a published dimension keeps its identity and changes title', async () => {
  const excel = installExcelShim();
  mocks.useWorkbook = true;
  const identity = { id: '0664ec8d-b4ef-4149-856b-538293d0830a', grain_rank: 0 };
  const response = (title: string, revenue: number) => ({
    query: { deployed_version_id: title === 'Product' ? 'A1' : 'A2', fact_group_id: 'sales', persona_id: 'west',
      filters: [{ dimension: 'status', operator: 'set', values: [title === 'Product' ? 'completed' : 'paid'] }],
      drill_filters: [{ dimension: 'status', operator: 'in', value: [title === 'Product' ? 'completed' : 'paid'] }] },
    data: [{ product: '0012', revenue }],
    annotation: {
      measures: { revenue: { title: 'Revenue', type: 'sum', id: '5d207487-7b8b-47b2-8f67-b37c96b84e28' } },
      dimensions: { product: { title, type: 'text', identity } },
    },
  });
  mocks.executeQuery.mockResolvedValueOnce(response('Product', 42))
    .mockResolvedValueOnce(response('Published product', 55));
  try {
    render(<ReportBuilder {...props('model-a', null)} />);
    await waitFor(() => expect(mocks.dimensionLibraryProps).not.toBeNull());
    act(() => {
      mocks.dimensionLibraryProps!.onAddToRows('product');
      mocks.measureLibraryProps!.onAddToValues('meas-1');
    });
    await act(async () => { await mocks.zoneProps!.onInsertTable(); });
    const [table] = excel.workbook.allTables();
    const metadata = await getTableMetadata('Sheet1!A1:B2', { bypassCache: true });
    expect(metadata).toMatchObject({ deployedVersionId: 'A1', factGroupId: 'sales', personaId: 'west' });
    expect(JSON.parse(metadata.dimensionIdentities ?? '{}')).toEqual({
      product: JSON.stringify([identity.id, identity.grain_rank]),
    });
    expect(table.bodyRows).toEqual([['0012', 42]]);
    expect((await resolveCellContext('Sheet1!B2', 42, '')).filters).toEqual([
      { column: 'status', op: 'in', value: ['completed'] },
    ]);

    const refreshed = await refreshTables('activeSheet');

    expect(refreshed.refreshed).toEqual([table.nameUnchecked]);
    expect(table.headers).toEqual(['Product', 'Revenue']);
    expect(table.bodyRows).toEqual([['0012', 55]]);
    expect((await resolveCellContext('Sheet1!B2', 55, '')).filters).toEqual([
      { column: 'status', op: 'in', value: ['paid'] },
    ]);
    expect((await getTableMetadata('Sheet1!A1:B2', { bypassCache: true })).deployedVersionId).toBe('A2');
  } finally {
    excel.restore();
  }
});

it('keys compatibility on an active measure filter while Values and Rows stay fixed', async () => {
  const { useFieldCompatibility } = await vi.importActual<typeof import('../hooks/useModel')>('../hooks/useModel');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  mocks.getFieldCompatibility.mockResolvedValue({ measures: {}, multi_measure: null });
  const activeItem: ZoneItem = { id: 'filter-measure', name: 'Amount', zone: 'filters', operator: 'gt', values: ['0'] };
  const inactiveItem: ZoneItem = { id: 'filter-measure', name: 'Amount', zone: 'filters' };
  const measure = { ...MEASURES[0], id: 'filter-measure', name: 'amount', display_name: 'Amount' };
  const filters = (item: ZoneItem) => buildMeasureFilters([item], { measures: [measure] });
  const { result, rerender } = renderHook(({ item }: { item: ZoneItem }) => useFieldCompatibility(
    'project', 'model', null, ['value-measure'], ['region'], undefined, ['region'], [], filters(item),
  ), { wrapper, initialProps: { item: inactiveItem } });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(mocks.getFieldCompatibility).toHaveBeenCalledTimes(1);
  expect(mocks.getFieldCompatibility).toHaveBeenLastCalledWith('project', 'model', expect.objectContaining({ measureFilters: [] }));

  rerender({ item: activeItem });
  await waitFor(() => expect(mocks.getFieldCompatibility).toHaveBeenCalledTimes(2));
  expect(mocks.getFieldCompatibility).toHaveBeenLastCalledWith('project', 'model', expect.objectContaining({
    measureIds: ['filter-measure', 'value-measure'],
    measureFilters: [{ measureId: 'filter-measure', operator: 'gt', values: ['0'], effectiveAggregation: 'sum' }],
  }));

  rerender({ item: inactiveItem });
  await waitFor(() => expect(mocks.getFieldCompatibility).toHaveBeenCalledTimes(2));
  client.clear();
});

it('fetches a fresh compatibility verdict when the normalized filter activates', async () => {
  const { useFieldCompatibility } = await vi.importActual<typeof import('../hooks/useModel')>('../hooks/useModel');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  mocks.getFieldCompatibility.mockResolvedValue({ measures: {}, multi_measure: null });
  const { result, rerender } = renderHook(({ item }: { item: ZoneItem }) => useFieldCompatibility(
    'project', 'model', null, ['measure'], ['product'], undefined, [],
    selectedCompatibilityIds([item], DIMENSIONS).dimensionIds,
  ), { wrapper, initialProps: { item: { id: 'product', name: 'Product', zone: 'filters' } } });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(mocks.getFieldCompatibility).toHaveBeenLastCalledWith('project', 'model', expect.objectContaining({ filterDimensionIds: [] }));
  rerender({ item: { id: 'product', name: 'Product', zone: 'filters', operator: 'equals', values: ['Bike'] } });
  await waitFor(() => expect(mocks.getFieldCompatibility).toHaveBeenCalledTimes(2));
  expect(mocks.getFieldCompatibility).toHaveBeenLastCalledWith('project', 'model', expect.objectContaining({ filterDimensionIds: ['product'] }));
  client.clear();
});

describe('Bug-9563: ReportBuilder hands the trace resolved names, never raw ids', () => {
  it('resolves the model and persona ids to their display names', async () => {
    render(<ReportBuilder {...props('model-a', 'persona-2')} />);
    await waitFor(() => expect(mocks.traceProps).not.toBeNull());
    expect(mocks.traceProps!.modelName).toBe('Sales Model');
    expect(mocks.traceProps!.personaName).toBe('Regional Manager');
  });

  it('follows a model and persona change', async () => {
    const { rerender } = render(<ReportBuilder {...props('model-a', 'persona-1')} />);
    rerender(<ReportBuilder {...props('model-b', null)} />);
    await waitFor(() => expect(mocks.traceProps!.modelName).toBe('Inventory Model'));
    expect(mocks.traceProps!.personaName).toBeNull();
  });
});

describe('Bug-8275: switching the model clears the report zones', () => {
  it('a field staged for one model is gone after switching to another', async () => {
    const { rerender } = render(<ReportBuilder {...props('model-a', null)} />);
    await waitFor(() => expect(mocks.measureLibraryProps).not.toBeNull());
    act(() => mocks.measureLibraryProps!.onAddToValues('meas-1'));
    await waitFor(() => expect(mocks.zoneProps!.items).toEqual([
      expect.objectContaining({ id: 'meas-1', zone: 'values' }),
    ]));

    rerender(<ReportBuilder {...props('model-b', null)} />);
    await waitFor(() => expect(mocks.zoneProps!.items).toEqual([]));
  });

  it('a re-render with the same model keeps the staged field', async () => {
    const { rerender } = render(<ReportBuilder {...props('model-a', null)} />);
    await waitFor(() => expect(mocks.measureLibraryProps).not.toBeNull());
    act(() => mocks.measureLibraryProps!.onAddToValues('meas-1'));
    await waitFor(() => expect(mocks.zoneProps!.items).toHaveLength(1));
    rerender(<ReportBuilder {...props('model-a', null)} />);
    expect(mocks.zoneProps!.items).toHaveLength(1);
  });
});
describe('ReportBuilder selected working group', () => {
  it('clears staged fields on a group switch even when model and persona stay the same', async () => {
    const {rerender} = render(<ReportBuilder {...props('model-a','persona-1')} scope={{factGroupId:'g1'}} />);
    await waitFor(() => expect(mocks.measureLibraryProps).not.toBeNull());
    act(() => mocks.measureLibraryProps!.onAddToValues('meas-1'));
    expect(mocks.zoneProps!.items).toHaveLength(1);
    rerender(<ReportBuilder {...props('model-a','persona-1')} scope={{factGroupId:'g2'}} />);
    await waitFor(() => expect(mocks.zoneProps!.items).toEqual([]));
  });

  it('passes the current group into execution and discards the previous group result before any sheet insertion', async () => {
    let complete!: (result: unknown) => void;
    mocks.executeQuery.mockImplementationOnce(() => new Promise(resolve => {complete=resolve;}));
    const {rerender} = render(<ReportBuilder {...props('model-a','persona-1')}
      scope={{factGroupId:'g1',principalKey:'user1',deployedVersionId:'v1'}} />);
    await waitFor(() => expect(mocks.measureLibraryProps).not.toBeNull());
    act(() => mocks.measureLibraryProps!.onAddToValues('meas-1'));
    let pending!: Promise<void>;
    act(() => {pending=mocks.zoneProps!.onInsertTable();});
    await waitFor(() => expect(complete).toBeDefined());
    expect(mocks.executeQuery).toHaveBeenCalledWith(expect.anything(),expect.objectContaining({
      modelId:'model-a',personaId:'persona-1',factGroupId:'g1',principalKey:'user1',deployedVersionId:'v1'}));
    rerender(<ReportBuilder {...props('model-a','persona-1')} scope={{factGroupId:'g2'}} />);
    await act(async () => {
      complete({data:[{revenue:10}],has_more:false}); await pending;
    });
    expect(mocks.insertTable).not.toHaveBeenCalled();
  });

  it('inserts CUBE formulas only for the scope the workbook records its one Tessallite connection for', async () => {
    const excel = installExcelShim();
    try {
      const kpi = { id: 'kpi-1', name: 'Revenue', value_measure_id: 'meas-1' } as Kpi;
      mocks.kpis = [kpi];
      const slugs = { tenantSlug: 'acme', projectSlug: 'retail' };
      const {rerender} = render(<ReportBuilder {...props('model-a','persona-1')} {...slugs} scope={{factGroupId:'g1'}} />);

      await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));
      expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
      expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.nativeConnectionNotRecorded, 'warning');
      expect(mocks.connWizardProps!.open).toBe(true);

      // The user sets the connection up for model A and confirms it in the wizard.
      const wizard = mocks.connWizardProps!;
      const modelA = nativeConnectionTarget(wizard.serverUrl, wizard.catalog, wizard.scope);
      expect(await recordNativeConnection(modelA)).toBe(true);
      await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));
      expect(mocks.insertKpiFormulas).toHaveBeenCalledWith(
        expect.objectContaining({ id: 'kpi-1' }), 'revenue', null, 'Tessallite', null);

      await act(async () => mocks.cubeWizardProps!.onInsertFormula('=CUBEVALUE("Tessallite","[Measures].[revenue]")', ''));
      expect(mocks.showToast).toHaveBeenCalledWith(
        templates.toasts.cubeValueFormulaInsertedNeedsConnection('Tessallite'), 'warning');
      mocks.insertFormula.mockClear();

      // Model B has a measure of the same name; the workbook connection still serves model A.
      mocks.insertKpiFormulas.mockClear();
      rerender(<ReportBuilder {...props('model-b','persona-1')} {...slugs} scope={{factGroupId:'g1'}} />);
      await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));
      act(() => mocks.cubeWizardProps!.onInsertFormula('=CUBEVALUE("Tessallite","[Measures].[revenue]")', 'B2'));
      expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
      expect(mocks.insertFormula).not.toHaveBeenCalled();
      expect(mocks.showToast).toHaveBeenCalledWith(
        templates.toasts.nativeConnectionOtherScope(modelA.endpoint, modelA.catalog), 'error');

      // The user starts changing the connection: the wizard withdraws the
      // confirmation, and reopening the workbook does not bring it back.
      expect(await withdrawNativeConnection()).toBe(true);
      excel.workbook.reloadSettings();
      mocks.showToast.mockClear();
      rerender(<ReportBuilder {...props('model-a','persona-1')} {...slugs} scope={{factGroupId:'g1'}} />);
      await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));
      expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
      expect(mocks.showToast).toHaveBeenCalledWith(strings.toasts.nativeConnectionNotRecorded, 'warning');
    } finally {
      excel.restore();
    }
  });

  it('accepts the connection the model\'s connection file creates for its default scope, and only that scope', async () => {
    const excel = installExcelShim();
    try {
      const kpi = { id: 'kpi-1', name: 'Revenue', value_measure_id: 'meas-1' } as Kpi;
      mocks.kpis = [kpi];
      const slugs = { tenantSlug: 'acme', projectSlug: 'retail' };
      // What model-service api/odc.py writes for this gateway and model: the
      // plain XMLA address and the qualified catalog.
      const odc = { endpoint: 'https://cleo:8080/api/v1/xmla/', catalog: 'acme__retail__sales' };
      expect(await recordNativeConnection(odc)).toBe(true);
      const defaultScope = { factGroupId: null, principalKey: 'user1', deployedVersionId: 'v1' };
      const {rerender} = render(<ReportBuilder {...props('model-a', null)} {...slugs} scope={defaultScope} />);

      await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));
      expect(mocks.insertKpiFormulas).toHaveBeenCalledWith(
        expect.objectContaining({ id: 'kpi-1' }), 'revenue', null, 'Tessallite', null);

      mocks.insertKpiFormulas.mockClear();
      rerender(<ReportBuilder {...props('model-a', null)} {...slugs} scope={{ ...defaultScope, factGroupId: 'g1' }} />);
      await act(async () => mocks.kpiLibraryProps!.onInsertKpiAsFormulas(kpi));
      expect(mocks.insertKpiFormulas).not.toHaveBeenCalled();
      expect(mocks.showToast).toHaveBeenCalledWith(
        templates.toasts.nativeConnectionOtherScope(odc.endpoint, odc.catalog), 'error');
    } finally {
      excel.restore();
    }
  });
});

it('does not insert a pending extraction after the report is unmounted during scope persistence', async () => {
  let complete!: (result: unknown) => void;
  mocks.executeQuery.mockImplementationOnce(()=>new Promise(resolve=>{complete=resolve;}));
  const {unmount} = render(<ReportBuilder {...props('model-a','persona-1')} scope={{factGroupId:'g1'}} />);
  await waitFor(()=>expect(mocks.measureLibraryProps).not.toBeNull());
  act(()=>mocks.measureLibraryProps!.onAddToValues('meas-1'));
  let pending!: Promise<void>;
  act(()=>{pending=mocks.zoneProps!.onInsertTable();});
  await waitFor(()=>expect(complete).toBeDefined());
  unmount();
  await act(async()=>{complete({data:[{revenue:47}],has_more:false});await pending;});
  expect(mocks.insertTable).not.toHaveBeenCalled();
});

it.each([
  { keys: ['7', '"7"', '9007199254740993', '1.25000000000000000001'] },
  { keys: [true] },
  { keys: [false] },
])('places advanced sets live on the resolved dimension with members $keys', async ({ keys }) => {
  let resolvePreview!: (preview: unknown) => void;
  mocks.previewNamedSet.mockReturnValueOnce(new Promise(resolve => { resolvePreview = resolve; }));
  render(<ReportBuilder {...props('model-a', 'persona-2')} />);
  await act(async () => mocks.namedSetLibraryProps!.onAddToRows({
    id: 'priority', name: 'Priority', list_type: 'advanced_mdx', expression: '[Chosen]',
  } as NamedSet));
  // An insert before the list has its chip would leave the list out.
  expect(mocks.zoneProps!.items).toEqual([]);
  expect(mocks.zoneProps!.insertDisabledReason).toBe(strings.reportBuilder.fieldBeingAdded);
  await act(async () => resolvePreview({
    bind_dimension: 'region', items: keys.map((key, i) => ({ ordinal: i + 1, key, caption: 'Display' })),
    total_count: keys.length, truncated: false,
  }));
  expect(mocks.zoneProps!.insertDisabledReason).toBeNull();
  // Membership stays live: the query names the list, and each execution sends
  // its current operands (pluginContract.test.ts).
  expect(mocks.zoneProps!.items).toContainEqual(expect.objectContaining({
    zone: 'rows', bindDimension: 'region', liveSet: true,
  }));
  expect(buildZoneFilters(mocks.zoneProps!.items, {})).toEqual([
    { dimension: 'region', operator: 'in', namedSet: { id: 'priority', name: 'Priority' } },
  ]);
});

it('inserts live scorecard formulas without prefetch and evaluates only static cells', async () => {
  mocks.kpis = [{ id: 'sales', name: 'Sales', value_measure_id: 'meas-1' } as Kpi];
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);
  const actions = mocks.kpiLibraryProps!;
  await act(async () => actions.onInsertScorecard());
  expect(mocks.evaluateKpiBatch).not.toHaveBeenCalled();
  expect(mocks.insertKpiScorecard.mock.calls[0][2]).toBe('sales');
  mocks.getInsertMode.mockResolvedValue('static');
  mocks.evaluateKpiBatch.mockResolvedValue([{ kpi_id: 'sales', value: 0, goal: 4, status: -1 }]);
  await act(async () => actions.onInsertScorecard());
  const [rows, , slug] = mocks.insertKpiScorecard.mock.calls[1];
  expect(slug).toBeUndefined();
  expect(rows[0]).toMatchObject({ evaluatedValue: 0, evaluatedGoal: 4, evaluatedStatus: -1 });
});

it('confirms only completed live and static measure inserts', async () => {
  render(<ReportBuilder {...props('model-a', 'persona-1')} />);
  const insert = () => mocks.measureLibraryProps!.onInsertMeasureAsFunction('meas-1');
  mocks.insertFormula.mockResolvedValueOnce(false);
  await act(insert);
  expect(mocks.showToast).not.toHaveBeenCalledWith(expect.any(String), 'success');
  await act(insert);
  expect(mocks.showToast).toHaveBeenLastCalledWith(strings.toasts.formulaInserted, 'success');
  mocks.getInsertMode.mockResolvedValue('static');
  mocks.executeQuery.mockResolvedValueOnce({ data: [{ revenue: null }] })
    .mockResolvedValueOnce({ data: [{ revenue: 0 }] });
  await act(insert);
  expect(mocks.insertLiteral).not.toHaveBeenCalled();
  expect(mocks.showToast).toHaveBeenLastCalledWith(strings.toasts.noMeasureValue, 'info');
  await act(insert);
  expect(mocks.insertLiteral).toHaveBeenCalledWith(0);
  expect(mocks.showToast).toHaveBeenLastCalledWith(strings.toasts.valueInserted, 'success');
});

it('explains refused named list drops without forwarding preview details to the toast', async () => {
  const list = { id: 'regions', name: 'Regions', bind_dimension: 'region' } as NamedSet;
  vi.mocked(previewNamedSet)
    .mockRejectedValueOnce(new ApiError(403, { detail: 'internal.table' }))
    .mockResolvedValueOnce({
      items: [], total_count: 0, truncated: false, explanation: null,
      warnings: ['Preview could not run the list query: internal.table'],
    });
  render(<ReportBuilder {...props('model-a', 'persona-2')} />);
  await act(async () => mocks.namedSetLibraryProps!.onAddToRows(list));
  expect(mocks.showToast).toHaveBeenLastCalledWith(strings.errors.denied, 'error');
  await act(async () => mocks.namedSetLibraryProps!.onAddToRows(list));
  expect(mocks.showToast).toHaveBeenLastCalledWith(strings.namedSetLibrary.previewIncomplete, 'warning');
});

it.each([
  ['The query service is temporarily unavailable.', () => strings.errors.busy],
  ['The list could not be evaluated.', () => strings.namedSetLibrary.previewEvaluationFailed],
  ['The complete list membership could not be retrieved.', () => strings.namedSetLibrary.previewTruncated],
  ['Access to this list is denied.', () => strings.errors.denied],
  ['A zone requires one flat dimension.', () => strings.namedSetLibrary.previewZone],
  ['The zone filter cannot represent this member identity exactly.', () => strings.namedSetLibrary.previewMember],
])('refuses to place an advanced set when the gateway reports %s', async (warning, message) => {
  vi.mocked(previewNamedSet).mockResolvedValueOnce({
    items: [], total_count: 0, truncated: false, explanation: null, warnings: [warning],
  });
  render(<ReportBuilder {...props('model-a', 'persona-2')} />);
  await act(async () => mocks.namedSetLibraryProps!.onAddToRows({
    id: 'priority', name: 'Priority', list_type: 'advanced_mdx', expression: '[Chosen]',
  } as NamedSet));
  expect(mocks.showToast).toHaveBeenLastCalledWith(message(), 'warning');
  expect(mocks.zoneProps!.items).not.toContainEqual(expect.objectContaining({ id: 'priority' }));
  expect(mocks.executeQuery).not.toHaveBeenCalled();
});
