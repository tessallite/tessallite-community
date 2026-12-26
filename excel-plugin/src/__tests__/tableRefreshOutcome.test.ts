/**
 * Deep review 0a82bd5c, DR-01 (Bug-10260) and DR-05 (Bug-10264): the Refresh
 * sheet data consumer must write only what the refreshed execution states.
 *
 * Runs the real `refreshTables` against an in-memory worksheet. Only the
 * transport (`executeQuery`), the model context, the metadata store and the
 * lock primitive are replaced; the rewrite, footer and PivotTable code under
 * test is the production path. Assertions read the resulting cells, footer
 * styling and persisted metadata together.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import type { ExecuteResponse } from '../types/tessallite';

vi.mock('../api/queryRouter', () => ({ executeQuery: vi.fn() }));
vi.mock('../utils/storage', async (orig) => ({
  ...(await orig<typeof import('../utils/storage')>()),
  getModelContext: vi.fn(),
}));
vi.mock('../utils/workbookMetadata', async (orig) => ({
  ...(await orig<typeof import('../utils/workbookMetadata')>()),
  getTableMetadata: vi.fn(),
  setTableMetadataWithinLock: vi.fn(),
  removeTableMetadataWithinLock: vi.fn(),
  withTableLocksKeys: vi.fn(async (_keys: unknown, fn: () => Promise<unknown>) => fn()),
}));

import { refreshTables } from '../utils/tableRefresh';
import { buildTableDrillMetadata, resultDrillColumns } from '../utils/drillMetadata';
import { ApiError } from '../api/client';
import { executeQuery } from '../api/queryRouter';
import { getModelContext } from '../utils/storage';
import { getTableMetadata, setTableMetadataWithinLock } from '../utils/workbookMetadata';
import { strings, templates } from '../i18n/strings';
import { FOOTER_FONT_COLOR, PARTIAL_FOOTER_FONT_COLOR } from '../utils/provenanceFooter';

// ---------------------------------------------------------------------------
// In-memory worksheet: one table "Sales" (Region, Orders) at A1 with two body
// rows and a Tessallite footer on the row below.
// ---------------------------------------------------------------------------

type Cell = string | number | boolean;
interface Font { italic?: boolean; size?: number; color?: string; bold?: boolean }

let grid: Map<string, Cell>;
let numberFormats: Map<string, string>;
let fonts: Map<number, Font>;
let bodyRows: number;
let pivots: { name: string; source?: string; external?: boolean; fails: boolean; refreshed: boolean }[];
let failNextSync: boolean;
// Bug-10612: UTF-8 bytes of the values queued since the last sync, and the
// size of each request (one per sync), as Office batches them.
let pendingBytes = 0;
let requestBytes: number[];

const COLS = 2;
const colLetter = (c: number) => String.fromCharCode(65 + c);
const tableAddress = () => `Sheet1!A1:${colLetter(COLS - 1)}${1 + bodyRows}`;
const cellAt = (r: number, c: number) => grid.get(`${r},${c}`);
const formatAt = (r: number, c: number) => numberFormats.get(`${r},${c}`) ?? 'General';
const footerRow = () => 1 + bodyRows;

function makeRange(r0: number, c0: number, rows: number, cols: number) {
  const font: Font = {};
  const range = {
    load: () => {},
    get values() {
      return Array.from({ length: rows }, (_, i) =>
        Array.from({ length: cols }, (_, j) => cellAt(r0 + i, c0 + j) ?? ''));
    },
    set values(v: Cell[][]) {
      pendingBytes += new TextEncoder().encode(JSON.stringify(v)).length;
      v.forEach((line, i) => line.forEach((cell, j) => grid.set(`${r0 + i},${c0 + j}`, cell)));
    },
    get formulas() { return this.values.map(line => line.map(() => '')); },
    format: {
      font: new Proxy(font, {
        set(target, key, value) {
          (target as Record<string, unknown>)[key as string] = value;
          for (let i = 0; i < rows; i++) fonts.set(r0 + i, { ...fonts.get(r0 + i), [key]: value });
          return true;
        },
      }),
    },
    get numberFormat() {
      return Array.from({ length: rows }, (_, i) =>
        Array.from({ length: cols }, (_, j) => formatAt(r0 + i, c0 + j)));
    },
    set numberFormat(formats: (string | null)[][]) {
      pendingBytes += new TextEncoder().encode(JSON.stringify(formats)).length;
      formats.forEach((line, i) => line.forEach((format, j) => {
        if (format !== null) numberFormats.set(`${r0 + i},${c0 + j}`, format);
      }));
    },
    // As Excel: a formats clear keeps the values, a contents clear keeps the formats.
    clear: (applyTo: string = 'all') => {
      if (applyTo !== 'formats') {
        for (let i = 0; i < rows; i++) for (let j = 0; j < cols; j++) grid.delete(`${r0 + i},${c0 + j}`);
      }
      if (applyTo !== 'contents') {
        for (let i = 0; i < rows; i++) {
          fonts.delete(r0 + i);
          for (let j = 0; j < cols; j++) numberFormats.delete(`${r0 + i},${c0 + j}`);
        }
      }
    },
    getCell: (i: number, j: number) => makeRange(r0 + i, c0 + j, 1, 1),
  };
  return range;
}

function installExcel(supportsDiscovery = true, exposesMethods = true) {
  vi.stubGlobal('Office', { context: { requirements: {
    isSetSupported: (name: string, version: string) =>
      name === 'ExcelApi' && (version === '1.2' || (version === '1.15' && supportsDiscovery)),
  } } });
  const sheet = { getRangeByIndexes: makeRange, protection: { load: () => {}, protected: false } };
  const table = {
    name: 'Sales',
    getRange: () => ({ load: () => {}, get address() { return tableAddress(); }, worksheet: sheet }),
    getHeaderRowRange: () => ({ load: () => {}, rowIndex: 0, columnIndex: 0, columnCount: COLS }),
    getDataBodyRange: () => ({
      load: () => {}, get rowCount() { return bodyRows; }, getLastRow: () => makeRange(bodyRows, 0, 1, COLS),
    }),
    resize: (range: { values: Cell[][] }) => { bodyRows = range.values.length - 1; },
  };
  const tables = { items: [table], load: () => {}, getItem: () => table };
  vi.stubGlobal('Excel', {
    ClearApplyTo: { contents: 'contents', formats: 'formats', all: 'all' },
    run: async (cb: (ctx: unknown) => Promise<unknown>) => cb({
      workbook: {
        functions: { date: () => ({ load: () => {}, value: 36526 }) },
        worksheets: { getActiveWorksheet: () => ({ tables }) },
        tables,
        pivotTables: {
          load: () => {},
          get items() {
            return pivots.map(p => ({
              name: p.name,
              ...(exposesMethods && {
                getDataSourceType: () => ({ value: p.external ? 'External' : 'LocalTable' }),
                getDataSourceString: () => ({ value: p.source ?? 'Sales' }),
              }),
              refresh: () => { if (p.fails) failNextSync = true; else p.refreshed = true; },
            }));
          },
        },
      },
      sync: async () => {
        if (pendingBytes > 0) requestBytes.push(pendingBytes);
        pendingBytes = 0;
        if (failNextSync) { failNextSync = false; throw new Error('PivotTable refresh failed'); }
      },
    }),
  });
}

function seedSheet(footer: string) {
  grid = new Map<string, Cell>([
    ['0,0', 'Region'], ['0,1', 'Orders'],
    ['1,0', 'EU'], ['1,1', 40],
    ['2,0', 'US'], ['2,1', 80],
    ['3,0', footer],
  ]);
  fonts = new Map();
  numberFormats = new Map();
  bodyRows = 2;
}

const COMPLETE_FOOTER =
  'Source: Tessallite | Model: Sales | Viewing as: Analyst | Result status: Complete | 2026-01-01 00:00 UTC';

function storedMetadata(overrides: Record<string, unknown> = {}) {
  return {
    projectId: 'proj-1',
    modelId: 'model-1',
    personaId: 'persona-A',
    semanticQuery: JSON.stringify({ measures: ['orders'], dimensions: ['region'] }),
    columnHeaders: JSON.stringify(['Region', 'Orders']),
    measureColumns: JSON.stringify({ orders: 'Orders' }),
    resultId: 'result-old',
    resultCompleteness: 'complete' as const,
    pluginVersion: '0.1.0',
    timestamp: '2026-01-01T00:00:00Z',
    ...overrides,
  };
}

function response(overrides: Partial<ExecuteResponse> = {}): ExecuteResponse {
  return {
    query: {
      measures: ['orders'], dimensions: ['region'], filters: [], measure_filters: [],
      order_by: [], limit: 50_000, offset: 0, persona_id: 'persona-A',
    },
    data: [{ region: 'EU', orders: 55 }],
    annotation: {
      measures: { orders: { title: 'Orders' } },
      dimensions: { region: { title: 'Region' } },
    },
    security_rules_applied: [],
    result_meta: {
      version: 1, result_id: 'result-new', completeness: 'complete', overflow: false, reasons: [],
      rows_returned: 1, effective_row_limit: 50000, limit_source: 'system_default',
      user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
    },
    ...overrides,
  } as ExecuteResponse;
}

function partialMeta() {
  return {
    version: 1, result_id: 'result-partial', completeness: 'partial', overflow: true, reasons: ['row_limit'],
    rows_returned: 1, effective_row_limit: 1, limit_source: 'system_default',
    user_requested_limit: null, total_rows: null, total_rows_lower_bound: 2,
  } as ExecuteResponse['result_meta'];
}

const savedMetadata = () =>
  vi.mocked(setTableMetadataWithinLock).mock.calls.at(-1)?.[1] as Record<string, unknown> | undefined;

beforeEach(() => {
  pivots = [];
  failNextSync = false;
  pendingBytes = 0;
  requestBytes = [];
  seedSheet(COMPLETE_FOOTER);
  installExcel();
  vi.mocked(getModelContext).mockResolvedValue({ projectId: 'proj-1', modelId: 'model-1' } as never);
  vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata() as never);
  vi.mocked(setTableMetadataWithinLock).mockResolvedValue(undefined as never);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it.each([1, 2, 3])('puts a source line left inside the table by an interrupted refresh back under %i rows', async count => {
  bodyRows = 3; // Excel took the source line in row 4 into the table.
  const data = Array.from({ length: count }, (_, i) => ({ region: `R${i}`, orders: i + 1 }));
  vi.mocked(executeQuery).mockResolvedValue(response({ data }));

  expect((await refreshTables('activeSheet', 'persona-A')).refreshed).toEqual(['Sales']);

  expect(bodyRows).toBe(count);
  expect(data.map((_, i) => [cellAt(1 + i, 0), cellAt(1 + i, 1)])).toEqual(data.map(row => [row.region, row.orders]));
  expect(String(cellAt(footerRow(), 0))).toMatch(/^Source: Tessallite \| Model: Sales/);
  expect(cellAt(footerRow() + 1, 0)).toBeUndefined();
});

it('identifies a drill snapshot without rerunning it as a report', async () => {
  vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata({
    semanticQuery: undefined, drillUnavailableReason: 'drill_extract',
  }) as never);
  const result = await refreshTables('activeSheet', 'persona-A');
  expect(result.skipped).toEqual([{ name: 'Sales', reason: strings.drill.snapshot }]);
  expect(executeQuery).not.toHaveBeenCalled();
});

it.each([
  [401, 'sign in'], [403, 'Permission denied'], [422, 'rebuild'], [429, 'Too many requests'],
])('explains why a table refresh was refused with HTTP %i', async (status, message) => {
  vi.mocked(executeQuery).mockRejectedValueOnce(new ApiError(status, { detail: 'internal.table' }));
  const result = await refreshTables('activeSheet', 'persona-A');
  expect(result.skipped).toEqual([{ name: 'Sales', reason: expect.stringContaining(message) }]);
  expect(result.refreshed).toEqual([]);
  expect(setTableMetadataWithinLock).not.toHaveBeenCalled();
});

it.each([
  ['@', '@', undefined, '"€"#,##0.00'],
  ['yyyy-mm-dd hh:mm:ss.000', '[ss].00', '#,##0.00" pcs"', '#,##0.00" pcs"'],
])('refreshes %s and %s cells to numeric formats and preserves custom numeric formats', async (regionFormat, ordersFormat, worksheetFormat, written) => {
  grid.set('1,1', 'pending');
  numberFormats.set('1,0', regionFormat);
  numberFormats.set('1,1', ordersFormat);
  numberFormats.set('2,1', '[Blue]#,##0.000 "days"');
  vi.mocked(executeQuery).mockResolvedValue(response({
    data: [{ region: '42.50', orders: 12.5 }, { region: '123456789012345.6', orders: 25 }, { region: '8', orders: 3 }],
    annotation: {
      measures: { orders: { title: 'Orders', type: 'number', format: 'currency', worksheet_format: worksheetFormat } },
      dimensions: { region: { title: 'Region', type: 'NUMERIC(18, 2)' } },
      timeDimensions: {},
    },
  }));

  const result = await refreshTables('activeSheet', 'persona-A', { currency: 'EUR' });

  expect(result.refreshed).toEqual(['Sales']);
  expect(formatAt(3, 1)).toBe('[Blue]#,##0.000 "days"');
  expect([cellAt(1, 0), cellAt(1, 1), cellAt(2, 0), cellAt(2, 1)]).toEqual([42.5, 12.5, '123456789012345.6', 25]);
  expect([formatAt(1, 0), formatAt(1, 1), formatAt(2, 0), formatAt(2, 1)]).toEqual([
    'General', written, '@', '[Blue]#,##0.000 "days"',
  ]);
});

it('refreshes a legacy date column to native dates and records its drill coordinate type', async () => {
  vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata({
    dimensionColumns: JSON.stringify({ Region: 'region' }),
  }) as never);
  grid.set('1,0', '2024-01-01');
  numberFormats.set('1,0', '@');
  vi.mocked(executeQuery).mockResolvedValue(response({
    data: [{ region: '2024-01-02', orders: 55 }, { region: null, orders: 0 }],
    annotation: {
      measures: { orders: { title: 'Orders', type: 'sum' } },
      dimensions: { region: { title: 'Region', type: 'DATE' } },
      timeDimensions: {},
    },
  }));

  const result = await refreshTables('activeSheet', 'persona-A');

  expect(result.refreshed).toEqual(['Sales']);
  expect([cellAt(1, 0), formatAt(1, 0), cellAt(2, 0)]).toEqual([45293, 'yyyy-mm-dd', '']);
  expect(JSON.parse(String(savedMetadata()?.dateTypes))).toEqual(['date', null]);
});

it('refreshes large integer members as distinct text cells', async () => {
  const members = [9007199254740989, 9007199254740991, '9007199254740992', '9007199254740993', '9223372036854770000'];
  numberFormats.set('1,0', '0');
  numberFormats.set('2,0', '#,##0');
  numberFormats.set('1,1', '#,##0');
  vi.mocked(executeQuery).mockResolvedValue(response({
    data: members.map(region => ({ region, orders: 9007199254740991 })),
    annotation: {
      measures: { orders: { title: 'Orders', type: 'sum' } },
      dimensions: { region: { title: 'Region', type: 'bigint' } },
      timeDimensions: {},
    },
  }));

  const result = await refreshTables('activeSheet', 'persona-A');

  expect(result.refreshed).toEqual(['Sales']);
  expect(members.map((_, index) => [cellAt(index + 1, 0), formatAt(index + 1, 0)]))
    .toEqual(members.map(value => [String(value), '@']));
  expect([cellAt(1, 1), formatAt(1, 1)]).toEqual([9007199254740991, '#,##0']);
});

it('refreshes a text minimum without rounding its identifier', async () => {
  const identifier = '123456789012345678';
  vi.mocked(executeQuery).mockResolvedValue(response({
    data: [{ region: 'EU', orders: identifier }],
    annotation: {
      timeDimensions: {},
      measures: { orders: { title: 'Orders', type: 'min' } },
      dimensions: { region: { title: 'Region', type: 'string' } },
    },
  }));

  const result = await refreshTables('activeSheet', 'persona-A');

  expect(result.refreshed).toEqual(['Sales']);
  expect([cellAt(1, 1), formatAt(1, 1)]).toEqual([identifier, '@']);
});

describe('refreshing a saved composed table', () => {
  const measureId = '5d207487-7b8b-47b2-8f67-b37c96b84e28';
  const identity = { id: '0664ec8d-b4ef-4149-856b-538293d0830a', grain_rank: 0 };
  const query = { dimensions: ['shared_period'], measures: ['orders'] };

  it('keeps the saved headers and writes typed values when captions change at the same grain', async () => {
    const header = 'Fiscal period';
    const annotation = { timeDimensions: { shared_period: { title: header, type: 'date', identity } } };
    const drill = buildTableDrillMetadata(annotation, resultDrillColumns(['shared_period'], annotation), [header]);
    const dimensionIdentities = JSON.stringify(drill.dimensionIdentities);
    const columnHeaders = JSON.stringify([header, 'Orders']);
    grid.set('0,0', header);
    vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata({
      semanticQuery: JSON.stringify(query),
      columnHeaders,
      dimensionColumns: JSON.stringify(drill.dimensionColumns),
      dimensionIdentities,
      measureColumns: JSON.stringify({ Orders: measureId }),
    }));
    vi.mocked(executeQuery).mockResolvedValue(response({
      data: [{ shared_period: '2024-01-02', orders: 55 }],
      annotation: {
        dimensions: {},
        timeDimensions: { shared_period: { title: 'Shared period', type: 'date', identity } },
        measures: { orders: { title: 'Order count', type: 'count', id: measureId } },
      },
    }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual(['Sales']);
    expect(cellAt(0, 0)).toBe(header);
    expect(cellAt(0, 1)).toBe('Orders');
    expect([cellAt(1, 0), formatAt(1, 0)]).toEqual([45293, 'yyyy-mm-dd']);
    expect(cellAt(1, 1)).toBe(55);
    expect(savedMetadata()?.columnHeaders).toBe(columnHeaders);
    expect(savedMetadata()?.dimensionIdentities).toBe(dimensionIdentities);
    expect(JSON.parse(String(savedMetadata()?.dateTypes))).toEqual(['date', null]);
  });

  it.each(['dimension key', 'dimension identity', 'dimension grain', 'measure'])(
    'rejects a changed %s even when its caption matches', async changed => {
    grid.set('0,0', 'Shared period');
    const annotation = { dimensions: { shared_period: { title: 'Shared period', type: 'integer', identity } } };
    const drill = buildTableDrillMetadata(annotation, resultDrillColumns(['shared_period'], annotation), ['Shared period']);
    vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata({
      semanticQuery: JSON.stringify(query),
      columnHeaders: JSON.stringify(['Shared period', 'Orders']),
      dimensionColumns: JSON.stringify(drill.dimensionColumns),
      dimensionIdentities: JSON.stringify(drill.dimensionIdentities),
      measureColumns: JSON.stringify({ Orders: measureId }),
    }));
    const key = changed === 'dimension key' ? 'other_period' : 'shared_period';
    const returnedIdentity = {
      id: changed === 'dimension identity' ? '19c56a9c-d05f-44ab-925b-e9e28454779b' : identity.id,
      grain_rank: changed === 'dimension grain' ? 1 : identity.grain_rank,
    };
    vi.mocked(executeQuery).mockResolvedValue(response({
      data: [{ [key]: 2024, orders: 55 }],
      annotation: {
        dimensions: { [key]: { title: 'Shared period', type: 'integer', identity: returnedIdentity } },
        timeDimensions: {},
        measures: { orders: {
          title: 'Orders', type: 'count',
          id: changed === 'measure' ? '156355ff-870b-494c-8a61-f27cefe59659' : measureId,
        } },
      },
    }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual([]);
    const header = changed === 'measure' ? 'Orders' : 'Shared period';
    expect(result.skipped).toEqual([{
      name: 'Sales',
      reason: templates.tableRefresh.columnRenamed(header, header),
    }]);
    expect(cellAt(1, 1)).toBe(40);
    expect(setTableMetadataWithinLock).not.toHaveBeenCalled();
  });

  it('asks for reinsertion when a saved composed table has no dimension identity', async () => {
    grid.set('0,0', 'shared_period');
    vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata({
      semanticQuery: JSON.stringify(query),
      columnHeaders: JSON.stringify(['shared_period', 'Orders']),
    }));
    vi.mocked(executeQuery).mockResolvedValue(response({
      data: [{ shared_period: 2024, orders: 55 }],
      annotation: {
        dimensions: { shared_period: { title: 'Shared period', type: 'integer', identity } },
        timeDimensions: {},
        measures: { orders: { title: 'Orders', type: 'count', id: measureId } },
      },
    }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.skipped).toEqual([{
      name: 'Sales',
      reason: strings.tableRefresh.missingDimensionIdentitySkip,
    }]);
    expect(cellAt(1, 1)).toBe(40);
    expect(setTableMetadataWithinLock).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// TP-01: row-security denial is not a business value
// ---------------------------------------------------------------------------

describe('TP-01 — a deny-all refresh writes nothing', () => {
  it('skips with a restriction reason and leaves cells and metadata untouched', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response({
      data: [{ region: null, orders: 0 }],
      security_rules_applied: ['__deny_all__'],
    }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual([]);
    expect(result.skipped).toEqual([{ name: 'Sales', reason: strings.tableRefresh.rowSecurityDeniedSkip }]);
    expect(cellAt(1, 1)).toBe(40);
    expect(cellAt(3, 0)).toBe(COMPLETE_FOOTER);
    expect(setTableMetadataWithinLock).not.toHaveBeenCalled();
  });

  it('writes a permitted zero as data', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response({ data: [{ region: 'EU', orders: 0 }] }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual(['Sales']);
    expect(result.warnings).toEqual([]);
    expect(cellAt(1, 1)).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// TP-02: completeness, result identity and persona describe the new execution
// ---------------------------------------------------------------------------

describe('TP-02 — refreshed status, identity and persona', () => {
  it('complete -> partial updates data, metadata, footer and warning together', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response({ result_meta: partialMeta() }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(cellAt(1, 1)).toBe(55);
    expect(savedMetadata()).toMatchObject({ resultCompleteness: 'partial', resultId: 'result-partial' });
    const footer = String(cellAt(footerRow(), 0));
    expect(footer.startsWith(strings.provenance.partialDataPrefix)).toBe(true);
    expect(footer).toContain(templates.provenance.partialResult(1, 2));
    expect(footer).not.toContain(strings.provenance.completeResult);
    expect(fonts.get(footerRow())).toMatchObject({ bold: true, color: PARTIAL_FOOTER_FONT_COLOR });
    expect(result.refreshed).toEqual(['Sales']);
    expect(result.warnings).toEqual([{ name: 'Sales', reason: strings.tableRefresh.partialResultWarning }]);
  });

  it('partial -> complete removes the stale PARTIAL marker', async () => {
    seedSheet(`${strings.provenance.partialDataPrefix}Source: Tessallite | Model: Sales | Viewing as: Analyst | ${templates.provenance.partialResult(2, 3)} | 2026-01-01 00:00 UTC`);
    vi.mocked(getTableMetadata).mockResolvedValue(
      storedMetadata({ resultCompleteness: 'partial', resultId: 'result-partial' }) as never,
    );
    vi.mocked(executeQuery).mockResolvedValue(response());

    const result = await refreshTables('activeSheet', 'persona-A');

    const footer = String(cellAt(footerRow(), 0));
    expect(footer.startsWith('Source: Tessallite | Model: Sales | Viewing as: Analyst')).toBe(true);
    expect(footer).toContain(strings.provenance.completeResult);
    expect(fonts.get(footerRow())).toMatchObject({ bold: false, color: FOOTER_FONT_COLOR });
    expect(savedMetadata()).toMatchObject({ resultCompleteness: 'complete', resultId: 'result-new' });
    expect(result.warnings).toEqual([]);
  });

  it.each(['persona-B', undefined])('records the executed persona when the requested persona is %s', async requested => {
    const filters = [{ dimension: 'status', operator: 'eq', value: 'completed', values: [] }];
    vi.mocked(executeQuery).mockResolvedValue(response({
      query: { ...response().query, persona_id: 'persona-B', deployed_version_id: 'V2', filters },
    }));

    await refreshTables('activeSheet', requested, { personaLabel: 'Finance' });

    expect(vi.mocked(executeQuery).mock.calls[0][1]).toMatchObject({ personaId: requested });
    expect(savedMetadata()).toMatchObject({ personaId: 'persona-B', deployedVersionId: 'V2',
      drillPopulation: JSON.stringify({ persona: 'persona-B', filters, dimensionColumns: { Region: 'region' } }) });
    const footer = String(cellAt(footerRow(), 0));
    expect(footer).toContain(requested ? 'Viewing as: Finance' : 'Viewing as: persona-B');
    expect(footer).not.toContain('Analyst');
    expect(footer).toContain('Model: Sales');
  });

  it('a result without result_meta is recorded as unknown, not the old complete', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response({ result_meta: undefined }));

    await refreshTables('activeSheet', 'persona-A');

    expect(savedMetadata()).toMatchObject({ resultCompleteness: 'unknown', resultId: undefined });
    expect(String(cellAt(footerRow(), 0))).toContain(strings.provenance.unknownResult);
  });

  it('a table from another model is skipped before any query (control)', async () => {
    vi.mocked(getModelContext).mockResolvedValue({ projectId: 'proj-1', modelId: 'model-2' } as never);

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.skipped).toEqual([{ name: 'Sales', reason: strings.tableRefresh.modelMismatchSkip }]);
    expect(executeQuery).not.toHaveBeenCalled();
    expect(cellAt(1, 1)).toBe(40);
  });

  it('refreshes against the model the pane shows, not the model another workbook stored last', async () => {
    vi.mocked(getModelContext).mockResolvedValue({ projectId: 'proj-1', modelId: 'model-2' } as never);
    vi.mocked(executeQuery).mockResolvedValue(response());

    const result = await refreshTables('activeSheet', 'persona-A', { model: { projectId: 'proj-1', modelId: 'model-1' } });

    expect(result.refreshed).toEqual(['Sales']);
    expect(vi.mocked(executeQuery).mock.calls[0][1]).toMatchObject({ projectId: 'proj-1', modelId: 'model-1' });
  });
});

// ---------------------------------------------------------------------------
// Bug-10387 (A3-08): refresh writes source strings as literal data, as insert does
// ---------------------------------------------------------------------------

describe('Bug-10387 — refresh never writes a data string through as a formula', () => {
  it.each(['=1+1', '+1+1', '-1+1', '@SUM(A1)'])('writes %s as literal text', async (value) => {
    vi.mocked(executeQuery).mockResolvedValue(response({ data: [{ region: value, orders: 55 }] }));

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual(['Sales']);
    expect(cellAt(1, 0)).toBe(`'${value}`);
  });

  it('leaves ordinary text, identifiers, negatives and booleans unchanged (control)', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response({
      data: [
        { region: 'EU', orders: -12.5 },
        { region: '00123', orders: 0 },
      ],
    }));

    await refreshTables('activeSheet', 'persona-A');

    expect(cellAt(1, 0)).toBe('EU');
    expect(cellAt(1, 1)).toBe(-12.5);
    expect(cellAt(2, 0)).toBe('00123');
  });
});

// ---------------------------------------------------------------------------
// Bug-10612: a large refresh is sent in several requests, each under the limit
// ---------------------------------------------------------------------------

describe('Bug-10612 — refresh writes a large body in requests under the Office limit', () => {
  const OFFICE_REQUEST_LIMIT = 5 * 1024 * 1024;

  it('a 12 MB non-ASCII refresh grows the table in several requests, then shrinks it', async () => {
    // 3000 rows of 2000 x 'é' (4000 bytes each): ~12 MB of values.
    const big = Array.from({ length: 3000 }, (_, i) => ({ region: `${i}:${'é'.repeat(2000)}`, orders: -i }));
    vi.mocked(executeQuery).mockResolvedValue(response({ data: big }));

    const grown = await refreshTables('activeSheet', 'persona-A');

    expect(grown.refreshed).toEqual(['Sales']);
    expect(requestBytes.length).toBeGreaterThanOrEqual(3);
    for (const bytes of requestBytes) expect(bytes).toBeLessThan(OFFICE_REQUEST_LIMIT);
    // Every row landed, in order, numbers still numbers; header kept.
    expect(bodyRows).toBe(3000);
    expect(cellAt(0, 0)).toBe('Region');
    expect(cellAt(1, 0)).toBe(big[0].region);
    expect(cellAt(3000, 0)).toBe(big[2999].region);
    expect(cellAt(3000, 1)).toBe(-2999);
    // Footer moved below the new body, provenance recorded.
    expect(String(cellAt(3001, 0))).toMatch(/^Source: Tessallite/);
    expect(savedMetadata()).toMatchObject({ resultId: 'result-new', resultCompleteness: 'complete' });

    // Shrink back to one row: the old rows and the old footer are cleared.
    requestBytes = [];
    vi.mocked(executeQuery).mockResolvedValue(response());
    const shrunk = await refreshTables('activeSheet', 'persona-A');

    expect(shrunk.refreshed).toEqual(['Sales']);
    expect(bodyRows).toBe(1);
    expect(cellAt(1, 0)).toBe('EU');
    expect(cellAt(1, 1)).toBe(55);
    expect(String(cellAt(2, 0))).toMatch(/^Source: Tessallite/);
    expect(cellAt(3, 0)).toBeUndefined();
    expect(cellAt(3001, 0)).toBeUndefined();
    expect(requestBytes).toHaveLength(1);
  });

  it('a small refresh stays one request (control)', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response());
    await refreshTables('activeSheet', 'persona-A');
    expect(requestBytes).toHaveLength(1);
  });
});

// ---------------------------------------------------------------------------
// TP-03: dependent PivotTable failures are visible; the table refresh stands
// ---------------------------------------------------------------------------

describe('TP-03 — dependent PivotTable refresh outcome', () => {
  it.each([
    [false, false], [false, true], [true, false],
  ])('warns once when sources cannot be checked (support %s, methods %s)', async (support, methods) => {
    installExcel(support, methods);
    pivots = [
      { name: 'Dependent', fails: false, refreshed: false },
      { name: 'Sales', source: 'Other', fails: false, refreshed: false },
      { name: 'Connection', external: true, fails: false, refreshed: false },
    ];
    vi.mocked(executeQuery).mockResolvedValue(response());

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual(['Sales']);
    expect(cellAt(1, 1)).toBe(55);
    expect(pivots.some(p => p.refreshed)).toBe(false);
    expect(result.warnings).toEqual([
      { name: strings.tableRefresh.pivotListFailedName, reason: strings.tableRefresh.pivotListFailedWarning },
    ]);
  });

  it('reports the failed PivotTable while keeping the table refresh and other pivots', async () => {
    pivots = [
      { name: 'Connection', external: true, fails: false, refreshed: false },
      { name: 'Other', source: 'Unrelated', fails: false, refreshed: false },
      { name: 'PivotBroken', fails: true, refreshed: false },
      { name: 'PivotOk', fails: false, refreshed: false },
    ];
    vi.mocked(executeQuery).mockResolvedValue(response());

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.refreshed).toEqual(['Sales']);
    expect(cellAt(1, 1)).toBe(55);
    expect(result.warnings).toEqual([
      { name: 'PivotBroken', reason: strings.tableRefresh.pivotRefreshFailedWarning },
    ]);
    expect(pivots[0].refreshed).toBe(false);
    expect(pivots[1].refreshed).toBe(false);
    expect(pivots[3].refreshed).toBe(true);
  });

  it('a normal refresh reports no PivotTable warning', async () => {
    pivots = [{ name: 'PivotOk', fails: false, refreshed: false }];
    vi.mocked(executeQuery).mockResolvedValue(response());

    const result = await refreshTables('activeSheet', 'persona-A');

    expect(result.warnings).toEqual([]);
    expect(pivots[0].refreshed).toBe(true);
  });
});

describe('current working group on saved table refresh', () => {
  it('executes the saved extraction under the current group and writes only that result', async () => {
    vi.mocked(executeQuery).mockResolvedValue(response());
    const result = await refreshTables('activeSheet','persona',{
      workingScope:{factGroupId:'g1',deployedVersionId:'v1'},isCurrent:()=>true});
    expect(executeQuery).toHaveBeenCalledWith(expect.anything(),expect.objectContaining({factGroupId:'g1',personaId:'persona'}));
    expect(result.refreshed).toEqual(['Sales']);
    expect(cellAt(1,1)).toBe(55);
  });
  it('keeps the previous sheet and provenance if deployment changes after list preview', async () => {
    const router = await vi.importActual<typeof import('../api/queryRouter')>('../api/queryRouter');
    vi.mocked(executeQuery).mockImplementationOnce(router.executeQuery);
    vi.mocked(getTableMetadata).mockResolvedValue(storedMetadata({
      semanticQuery: JSON.stringify({ measures: ['orders'], dimensions: ['region'], filters: [
        { dimension: 'region', operator: 'in', namedSet: { id: 'selected', name: 'Selected Regions' } },
      ] }),
    }) as never);
    const before = Array.from(grid.entries());
    let version = 'v1';
    const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
      if (String(url).endsWith('/execute')) {
        const body = JSON.parse(String(init?.body));
        if (body.expected_deployed_version_id !== version) return new Response('{}', { status: 409 });
        return new Response(JSON.stringify(response({ data: [{ region: 'EU', orders: 100 }] })));
      }
      if (String(url).includes('/preview?')) {
        version = 'v2';
        return new Response(JSON.stringify({ items: [{ key: 'EU' }], total_count: 1, truncated: false }));
      }
      return new Response(JSON.stringify([{ id: 'selected', bind_dimension: 'region', list_type: 'filtered' }]));
    });
    try {
      const result = await refreshTables('activeSheet', 'persona-A', { workingScope: { deployedVersionId: 'v1' } });
      expect(fetch).toHaveBeenCalledTimes(3);
      expect(result.refreshed).toEqual([]);
      expect(result.skipped).toEqual([{ name: 'Sales', reason: strings.provenance.listUnavailable }]);
      expect(Array.from(grid.entries())).toEqual(before);
      expect(setTableMetadataWithinLock).not.toHaveBeenCalled();
    } finally {
      fetch.mockRestore();
    }
  });

  it('does not rewrite cells or provenance after the captured scope becomes stale', async () => {
    let current=true;
    vi.mocked(executeQuery).mockImplementationOnce(async () => {current=false; return response();});
    const before=Array.from(grid.entries());
    const result = await refreshTables('activeSheet','persona',{workingScope:{factGroupId:'g1'},isCurrent:()=>current});
    expect(result.refreshed).toEqual([]);
    expect(Array.from(grid.entries())).toEqual(before);
    expect(setTableMetadataWithinLock).not.toHaveBeenCalled();
  });
});
