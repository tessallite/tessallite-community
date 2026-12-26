import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { installExcelShim } from '../../tests-harness/lib/excelShim';
import * as workbookMetadata from '../utils/workbookMetadata';
import { buildDrillRequestContext, resolveCellContext } from '../utils/cellContext';
import { drillPopulation, worksheetDrillScope } from '../utils/drillMetadata';
import { ApiError } from '../api/client';
import { drillThrough, getDrillOptions } from '../api/queryRouter';
import DrillPanel from '../components/DrillThrough/DrillPanel';
import { strings } from '../i18n/strings';

vi.mock('../api/queryRouter', () => ({ drillThrough: vi.fn(), getDrillOptions: vi.fn() }));

const ORDERS_PATH = { hierarchy_id: 'orders', hierarchy_name: 'Orders', current_level_name: '', next_level_name: '' };
const NO_COLUMN_REASON = 'None of the detail columns of this drill-through is available with your current access.';

const CELL_CONTEXT = { expected_deployed_version_id: "v1", filters: [{ column: 'status', op: 'in', value: ['completed'] }], persona_id: 'sales' };

beforeEach(() => { vi.resetAllMocks(); });

function renderPanel(onInsertSheet = vi.fn()) {
  render(<DrillPanel open onClose={vi.fn()} measureId="measure" measureName="Revenue" context={CELL_CONTEXT}
    projectId="project" modelId="model" onInsertSheet={onInsertSheet} />);
}

function page(rows: Record<string, unknown>[], hasMore: boolean, nextCursor?: string, columns = ['region', 'amount']) {
  return {
    project_id: 'project', model_id: 'executed', model_name: 'Orders',
    persona_id: 'resolved', persona_name: 'Sales', complete: !hasMore,
    columns, measure_column: 'amount', rows,
    page: { cursor: '', has_more: hasMore, next_cursor: nextCursor }, drill_mode: 'step', rows_returned: rows.length,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

it('inserts drill details as text, numbers, booleans and blank cells', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([
    { hierarchy_id: 'orders', hierarchy_name: 'Orders', current_level_name: '', next_level_name: '' },
  ]);
  vi.mocked(drillThrough).mockResolvedValue({
    project_id: 'project', model_id: 'model', model_name: null,
    persona_id: null, persona_name: null, complete: true,
    columns: ['code', 'account_id', 'amount', 'units', 'posted', 'posted_on', 'recorded_at'],
    column_types: {
      code: 'varchar(10)', account_id: 'decimal(38,20)', amount: 'decimal(38,20)', units: 'integer', posted: 'boolean',
      posted_on: 'DATE', recorded_at: 'timestamp(3) without time zone',
    },
    measure_column: 'amount',
    rows: [
      { code: '0042', account_id: '9007199254740993', amount: '-12.75', units: 2, posted: false },
      { code: '1E5', account_id: '9007199254740994', amount: '0.100000000000000001', units: '0', posted: true },
      { code: '2024-01-01', account_id: '42', amount: null, units: 7, posted: false,
        posted_on: '2024-01-01', recorded_at: '2024-01-01T14:30:00' },
      { code: 'tiny', account_id: '1e16', amount: '2.22508e-308', units: 1, posted: true },
      { code: 'subnormal', account_id: 9007199254740991, amount: '1e-309', units: 1, posted: true },
    ],
    page: { cursor: '', has_more: false },
    drill_mode: 'leaf',
    rows_returned: 5,
  });
  const onInsertSheet = vi.fn();
  render(<DrillPanel open onClose={vi.fn()} measureId="measure" measureName="Revenue" context={{}} onInsertSheet={onInsertSheet} />);

  fireEvent.click(await screen.findByText('Orders'));
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.insertSheet }));

  expect(onInsertSheet).toHaveBeenCalledWith(
    ['code', 'account_id', 'amount', 'units', 'posted', 'posted_on', 'recorded_at'],
    [
      ['0042', '9007199254740993', -12.75, 2, false, '', ''],
      ['1E5', '9007199254740994', 0.1, 0, true, '', ''],
      ['2024-01-01', 42, '', 7, false, '2024-01-01', '2024-01-01T14:30:00'],
      ['tiny', '1e16', 2.22508e-308, 1, true, '', ''],
      ['subnormal', '9007199254740991', '1e-309', 1, true, '', ''],
    ],
    expect.objectContaining({
      columnTypes: [undefined, undefined, undefined, undefined, undefined, 'date', 'timestamp'],
      personaLabel: strings.persona.default, resultCompleteness: 'complete',
    }),
  );
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  try {
    fireEvent.click(screen.getByRole('button', { name: strings.drill.copyTsv }));
    const fields = writeText.mock.calls[0][0].split('\n').slice(1).map((line: string) => line.split('\t'));
    expect(fields.map((row: string[]) => row[1])).toEqual([
      "'9007199254740993", "'9007199254740994", "42", "'1e16", "'9007199254740991",
    ]);
    expect(fields[0].slice(0, 4)).toEqual(["'0042", "'9007199254740993", "-12.75", "2"]);
    // Excel pastes the HTML grid; there an identifier is text without an apostrophe.
    const write = vi.fn().mockResolvedValue(undefined);
    class Item { constructor(readonly parts: Record<string, Blob>) {} }
    vi.stubGlobal('ClipboardItem', Item);
    vi.stubGlobal('navigator', { clipboard: { write, writeText } });
    fireEvent.click(screen.getByRole('button', { name: strings.drill.copyTsv }));
    const grid = document.createElement('div');
    grid.innerHTML = await new Promise<string>(resolve => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText((write.mock.calls[0][0][0] as Item).parts['text/html']);
    });
    const ids = [...grid.querySelectorAll('tbody tr')].map(row => row.children[1]);
    expect(ids.map(cell => cell.textContent)).toEqual([
      '9007199254740993', '9007199254740994', '42', '1e16', '9007199254740991',
    ]);
    expect(ids.map(cell => cell.hasAttribute('style'))).toEqual([true, true, false, true, true]);
  } finally {
    vi.unstubAllGlobals();
  }
  const amounts = onInsertSheet.mock.calls[0][1].map((row: unknown[]) => row[2]);
  // SUM over a cell range includes numeric cells and skips text and blanks.
  const sumNumericCells = (cells: unknown[]) => cells.reduce<number>((sum, value) =>
    typeof value === 'number' ? sum + value : sum, 0);
  expect(sumNumericCells(amounts.slice(0, 3))).toBeCloseTo(-12.65, 12);
  expect(sumNumericCells(amounts.slice(3))).toBe(2.22508e-308);
});

it.each([
  ['the drill paths', false, () => {
    vi.mocked(getDrillOptions).mockRejectedValue(new ApiError(409, {
      detail: { error_code: 'MODEL_NOT_DEPLOYED', detail: 'Model is not deployed; click Deploy in the Model Builder.' },
    }));
  }, strings.errors.deploy],
  ['the detail rows of a cell no hierarchy steps down from', false, () => {
    vi.mocked(getDrillOptions).mockResolvedValue([]);
    vi.mocked(drillThrough).mockRejectedValue(new ApiError(403, {
      detail: { error_code: 'DRILL_NO_COLUMN_AVAILABLE', detail: NO_COLUMN_REASON },
    }));
  }, strings.errors.noColumns],
  ['a hierarchy step-down', true, () => {
    vi.mocked(getDrillOptions).mockResolvedValue([ORDERS_PATH]);
    vi.mocked(drillThrough).mockRejectedValue(new ApiError(409, {
      detail: { error_code: 'HIERARCHY_NOT_DRILLABLE', detail: 'Hierarchy orders is not drillable from the current cell' },
    }));
  }, strings.errors.hierarchy],
])('shows the reason the query router refused %s', async (_request, choosesPath, arrange, reason) => {
  arrange();
  renderPanel();
  if (choosesPath) fireEvent.click(await screen.findByText('Orders'));

  expect((await screen.findByRole('alert')).textContent).toBe(reason);
  expect(screen.queryByRole('table')).toBeNull();
});

it.each([
  ['no hierarchy steps down from the cell', [], false],
  ['they are chosen beside a hierarchy', [ORDERS_PATH], true],
])('asks for the contributing detail rows when %s, and continues them', async (_case, hierarchies, chooses) => {
  vi.mocked(getDrillOptions).mockResolvedValue(hierarchies);
  vi.mocked(drillThrough)
    .mockResolvedValueOnce(page([{ OrderID: 'ORD-1', Revenue: 25 }], true, 'page-2', ['OrderID', 'Revenue']))
    .mockResolvedValueOnce(page([{ OrderID: 'ORD-2', Revenue: 15 }], false, undefined, ['OrderID', 'Revenue']));
  const insert = vi.fn();
  renderPanel(insert);
  if (chooses) {
    // Reached from the keyboard: the entry takes focus and Enter runs it.
    const detail = await screen.findByRole('button', { name: strings.drill.detailRows });
    act(() => detail.focus());
    expect(document.activeElement).toBe(detail);
    fireEvent.keyDown(detail, { key: 'Enter' });
  }

  expect(await screen.findByRole('columnheader', { name: 'OrderID' })).toBeTruthy();
  expect(screen.getByRole('columnheader', { name: 'Revenue' })).toBeTruthy();
  expect(screen.getByRole('cell', { name: 'ORD-1' })).toBeTruthy();
  expect(screen.getByRole('cell', { name: '25' })).toBeTruthy();
  expect(drillThrough).toHaveBeenLastCalledWith('measure', { ...CELL_CONTEXT, detail_rows: true }, undefined);

  fireEvent.click(screen.getByRole('button', { name: strings.drill.insertSheet }));
  expect(insert.mock.lastCall?.[2]).toMatchObject({
    projectId: 'project', modelId: 'executed', modelLabel: 'Orders', personaId: 'resolved', personaLabel: 'Sales',
    drillUnavailableReason: 'drill_extract', resultCompleteness: 'partial', resultStatus: expect.stringContaining('at least 2'),
  });
  fireEvent.click(screen.getByRole('button', { name: strings.drill.loadMore }));

  expect(await screen.findByRole('cell', { name: 'ORD-2' })).toBeTruthy();
  expect(screen.getByRole('cell', { name: 'ORD-1' })).toBeTruthy();
  expect(drillThrough).toHaveBeenLastCalledWith('measure', { ...CELL_CONTEXT, detail_rows: true }, 'page-2');
  fireEvent.click(screen.getByRole('button', { name: strings.drill.insertSheet }));
  expect(insert.mock.lastCall?.[1]).toEqual([['ORD-1', 25], ['ORD-2', 15]]);
  expect(insert.mock.lastCall?.[2].resultCompleteness).toBe('complete');
});

it('shows and inserts only the rows of the latest drill path when an earlier one answers late', async () => {
  const regions = { ...ORDERS_PATH, hierarchy_id: 'regions', hierarchy_name: 'Regions' };
  vi.mocked(getDrillOptions).mockResolvedValue([ORDERS_PATH, regions]);
  const orders = deferred<ReturnType<typeof page>>();
  const ordersRefused = deferred<ReturnType<typeof page>>();
  vi.mocked(drillThrough)
    .mockReturnValueOnce(orders.promise)
    .mockResolvedValueOnce(page([{ city: 'Leeds', amount: '20' }], false, undefined, ['city', 'amount']))
    .mockReturnValueOnce(ordersRefused.promise)
    .mockResolvedValueOnce(page([{ city: 'Leeds', amount: '20' }], false, undefined, ['city', 'amount']));
  const onInsertSheet = vi.fn();
  renderPanel(onInsertSheet);

  fireEvent.click(await screen.findByText('Orders'));
  fireEvent.click(screen.getByText('Regions'));
  expect(await screen.findByRole('cell', { name: 'Leeds' })).toBeTruthy();
  await act(async () => { orders.resolve(page([{ order: 'ORD-9', amount: '100' }], false, undefined, ['order', 'amount'])); });

  expect(screen.getByRole('cell', { name: 'Leeds' })).toBeTruthy();
  expect(screen.queryByRole('cell', { name: 'ORD-9' })).toBeNull();
  expect(screen.getByText(/1 hierarchy row loaded/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: strings.drill.insertSheet }));
  expect(onInsertSheet.mock.lastCall?.[0]).toEqual(['city', 'amount']);
  expect(onInsertSheet.mock.lastCall?.[1].map((row: unknown[]) => row[0])).toEqual(['Leeds']);

  fireEvent.click(screen.getByText('Orders'));
  fireEvent.click(screen.getByText('Regions'));
  expect(await screen.findByRole('cell', { name: 'Leeds' })).toBeTruthy();
  await act(async () => { ordersRefused.reject(new ApiError(409, { detail: { detail: 'Stale request refused.' } })); });

  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.getByRole('cell', { name: 'Leeds' })).toBeTruthy();
});

it('keeps loaded rows and states the refusal when a further page is refused', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([ORDERS_PATH]);
  vi.mocked(drillThrough)
    .mockResolvedValueOnce(page([{ region: 'West', amount: '10' }], true, 'next-page'))
    .mockRejectedValueOnce(new ApiError(409, {
      detail: { error_code: 'STALE_CURSOR', detail: 'Cursor order shape changed; restart the drill.' },
    }));
  renderPanel();
  fireEvent.click(await screen.findByText('Orders'));
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.loadMore }));

  expect((await screen.findByRole('alert')).textContent).toBe(strings.errors.stale);
  expect(screen.getByRole('cell', { name: 'West' })).toBeTruthy();
});

it.each([true, false])('keeps an incomplete result partial without a cursor (has_more=%s)', async hasMore => {
  vi.mocked(getDrillOptions).mockResolvedValue([ORDERS_PATH]);
  vi.mocked(drillThrough).mockResolvedValue({ ...page([{ region: 'West', amount: '10' }], hasMore), complete: false });
  const insert = vi.fn();
  renderPanel(insert);
  fireEvent.click(await screen.findByText('Orders'));

  expect(await screen.findByRole('cell', { name: 'West' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: strings.drill.loadMore })).toBeNull();
  expect(screen.getByText(strings.drill.moreNotLoadable, { exact: false })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: strings.drill.insertSheet }));
  expect(insert.mock.lastCall?.[2].resultCompleteness).toBe('partial');
});

it('discards the loaded rows if the resolved persona changes during paging', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([]);
  vi.mocked(drillThrough)
    .mockResolvedValueOnce(page([{ region: 'West' }], true, 'next'))
    .mockResolvedValueOnce({ ...page([{ region: 'East' }], false), persona_id: 'different' });
  renderPanel();
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.loadMore }));
  expect((await screen.findByRole('alert')).textContent).toBe(strings.errors.stale);
  expect(screen.queryByRole('table')).toBeNull();
});

it('protects clipboard cells and marks a partial worksheet while retaining negative numbers', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  try {
    vi.mocked(getDrillOptions).mockResolvedValue([]);
    vi.mocked(drillThrough).mockResolvedValue({
      ...page([{ '=label': '=1+2', amount: '-5', code: '2026-01-05', day: '2026-01-05', at: '2026-01-05T14:30:00+02:00' }],
        true, 'next', ['=label', 'amount', 'code', 'day', 'at']),
      column_types: { amount: 'numeric', code: 'varchar', day: 'DATE', at: 'timestamptz' },
    });
    const insert = vi.fn();
    renderPanel(insert);
    fireEvent.click(await screen.findByRole('button', { name: strings.drill.copyTsv }));
    expect(writeText).toHaveBeenCalledWith("'=label\tamount\tcode\tday\tat\n'=1+2\t-5\t'2026-01-05\t2026-01-05\t2026-01-05 12:30:00\n" + strings.drill.partial);
    fireEvent.click(screen.getByRole('button', { name: strings.drill.insertSheet }));
    expect(insert).toHaveBeenCalledWith(['=label', 'amount', 'code', 'day', 'at'],
      [['=1+2', -5, '2026-01-05', '2026-01-05', '2026-01-05T14:30:00+02:00']], expect.objectContaining({resultCompleteness: 'partial'}));
  } finally {
    if (original) Object.defineProperty(navigator, 'clipboard', original);
    else Reflect.deleteProperty(navigator, 'clipboard');
  }
});

it.each([false, true])('drills only the saved completed GB order with reassignment=%s', async reassigned => {
  const shim = installExcelShim();
  const sheet = shim.workbook.sheet('Sheet1')!;
  [['Country', 'Amount'], ['GB', 100], ['FR', 900]].forEach((line, row) =>
    line.forEach((value, col) => sheet.setCell(row, col, value)));
  const { drillExecution, ...scope } = worksheetDrillScope({ deployed_version_id: 'v1', persona_id: 'west',
    filters: [{ dimension: 'status', operator: 'in', values: ['completed'] }] });
  const read = vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({
    ...scope, drillPopulation: drillPopulation(drillExecution, { Country: 'country' }),
    projectId: 'project', modelId: 'executed', columnHeaders: '["Country","Amount"]', measureColumns: '{"Amount":"measure"}', _tableStart: 'A1',
  } as Partial<workbookMetadata.TableMetadata>);
  const cell = await resolveCellContext('Sheet1!B2', 100, '').finally(() => {
    read.mockRestore();
    shim.restore();
  });
  const context = buildDrillRequestContext(cell, reassigned ? 'east' : 'west');
  const insert = vi.fn();
  const filters = [{ column: 'status', op: 'in', value: ['completed'] }];
  if (reassigned) vi.mocked(getDrillOptions).mockRejectedValue(new ApiError(403, { detail: 'Persona withdrawn' }));
  else vi.mocked(getDrillOptions).mockResolvedValue([]);
  vi.mocked(drillThrough).mockImplementation(async (_, request) => {
    const orders = [{ country: 'GB', amount: 100 }, { country: 'FR', amount: 900 }];
    const gb = JSON.stringify(request.grouping_levels) === JSON.stringify([{ column: 'country', op: 'eq', value: 'GB' }]);
    const rows = gb && JSON.stringify(request.filters) === JSON.stringify(filters) ? orders.slice(0, 1) : orders;
    return { ...page(rows, false, undefined, ['country', 'amount']), persona_id: 'west' };
  });
  render(<DrillPanel open onClose={vi.fn()} measureId={cell.measureId!} measureName="Amount"
    context={context} onInsertSheet={insert} />);
  expect(getDrillOptions).toHaveBeenCalledWith('measure', expect.objectContaining({ persona_id: 'west', filters,
    grouping_levels: [{ column: 'country', op: 'eq', value: 'GB' }] }));
  if (reassigned) {
    expect((await screen.findByRole('alert')).textContent).toBe(strings.drill.accessChanged);
    expect(screen.queryByRole('table')).toBeNull();
    expect(drillThrough).not.toHaveBeenCalled();
    expect(insert).not.toHaveBeenCalled();
    return;
  }
  const button = await screen.findByRole('button', { name: strings.drill.insertAll });
  await act(async () => { fireEvent.click(button); });
  expect(drillThrough).toHaveBeenLastCalledWith('measure', expect.objectContaining({ persona_id: 'west', filters }), undefined);
  expect(insert.mock.lastCall?.[1]).toEqual([['GB', 100]]);
});

it('inserts all detail pages from a hierarchy cell with the original filters and persona', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([ORDERS_PATH]);
  vi.mocked(drillThrough)
    .mockResolvedValueOnce(page([{ region: 'West', amount: 15 }], false, undefined, ['region']))
    .mockResolvedValueOnce(page([{ region: 'A', amount: 10 }], true, 'second'))
    .mockResolvedValueOnce(page([{ region: 'B', amount: 5 }], false));
  const insert = vi.fn();
  renderPanel(insert);
  fireEvent.click(await screen.findByText('Orders'));
  const button = await screen.findByRole('button', { name: strings.drill.insertAll });
  await act(async () => { fireEvent.click(button); });
  expect(drillThrough).toHaveBeenLastCalledWith('measure', { ...CELL_CONTEXT, detail_rows: true, limit: 10000 }, 'second');
  expect(insert).toHaveBeenCalledWith(['region', 'amount'], [['A', 10], ['B', 5]], expect.objectContaining({resultCompleteness: 'complete', modelId: 'executed', personaId: 'resolved'}));
});

it('refuses full insertion across a change of resolved persona', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([]);
  const first = page([{ region: 'West' }], true, 'more');
  vi.mocked(drillThrough).mockResolvedValueOnce(first).mockResolvedValueOnce(first)
    .mockResolvedValueOnce({ ...page([{ region: 'East' }], false), persona_id: 'different' });
  const insert = vi.fn();
  renderPanel(insert);
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.insertAll }));
  expect((await screen.findByRole('alert')).textContent).toBe(strings.drill.accessChanged);
  expect(insert).not.toHaveBeenCalled();
});

it.each([false, true])('rejects a reassigned persona on the first export page with more=%s', async more => {
  vi.mocked(getDrillOptions).mockResolvedValue([]);
  vi.mocked(drillThrough)
    .mockResolvedValueOnce({ ...page([{ region: 'West' }], false), persona_id: 'west' })
    .mockResolvedValueOnce({ ...page([{ region: 'East' }], more, 'next'), persona_id: 'east' });
  const insert = vi.fn();
  render(<DrillPanel open onClose={vi.fn()} measureId="measure" measureName="Revenue"
    context={{}} projectId="project" modelId="executed" onInsertSheet={insert} />);
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.insertAll }));
  expect((await screen.findByRole('alert')).textContent).toBe(strings.drill.accessChanged);
  expect(drillThrough).toHaveBeenLastCalledWith('measure', expect.objectContaining({ persona_id: 'west' }), undefined);
  expect(screen.queryByText('West')).toBeNull();
  expect(insert).not.toHaveBeenCalled();
});

it('stops before loading details when a saved deployment is no longer served', async () => {
  vi.mocked(getDrillOptions).mockRejectedValue(new ApiError(409, { detail: 'Deployed model changed; reload its field surface' }));
  const insert = vi.fn();
  renderPanel(insert);
  expect((await screen.findByRole('alert')).textContent).toBe(strings.drill.modelChanged);
  expect(drillThrough).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: strings.drill.insertAll })).toBeNull();
  expect(insert).not.toHaveBeenCalled();
});

it('refuses a full insert if the final page cannot be reached', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([]);
  vi.mocked(drillThrough).mockResolvedValue(page([{ region: 'West', amount: 10 }], true));
  const insert = vi.fn();
  renderPanel(insert);
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.insertAll }));
  expect((await screen.findByRole('alert')).textContent).toBe(strings.drill.incomplete);
  expect(insert).not.toHaveBeenCalled();
});

it('requires a refreshed cell when the model changes before full insert', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([]);
  vi.mocked(drillThrough).mockResolvedValueOnce(page([{ region: 'West' }], false))
    .mockRejectedValueOnce(new ApiError(409, { detail: 'Deployed model changed; reload its field surface' }));
  const insert = vi.fn();
  renderPanel(insert);
  fireEvent.click(await screen.findByRole('button', { name: strings.drill.insertAll }));
  expect((await screen.findByRole('alert')).textContent).toBe(strings.drill.modelChanged);
  expect(drillThrough).toHaveBeenLastCalledWith('measure', expect.objectContaining({
    expected_deployed_version_id: 'v1',
  }), undefined);
  expect(insert).not.toHaveBeenCalled();
  expect(screen.queryByRole('table')).toBeNull();
});

it('distinguishes cached source rows and failed refreshes from live reads', async () => {
  vi.mocked(getDrillOptions).mockResolvedValue([]);
  const timestamp = '2025-01-01T12:00:00Z';
  vi.mocked(drillThrough)
    .mockResolvedValueOnce({...page([{region: 'West'}], true, 'next'), cache_status: 'cache_hit',
      freshness: {is_live: true, is_stale: false}})
    .mockResolvedValueOnce({...page([{region: 'East'}], false), freshness: {
      is_live: false, is_stale: false, latest_refresh_failed: true, last_refreshed_at: timestamp,
    }});
  renderPanel();
  await screen.findByText(strings.drill.cached);
  expect(screen.queryByText(strings.drill.live)).toBeNull();
  fireEvent.click(screen.getByRole('button', {name: strings.drill.loadMore}));
  expect((await screen.findByText(/Latest refresh failed/)).textContent)
    .toContain(strings.drill.refreshed + ' ' + new Date(timestamp).toLocaleString());
});
