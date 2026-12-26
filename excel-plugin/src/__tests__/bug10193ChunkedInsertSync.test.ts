/**
 * Bug-10193: Excel on the web rejects a request larger than about 5 MB. The
 * limit applies to each `context.sync()`, which sends every queued write in
 * one request. The first fix split a large extract into 4 MB chunks but queued
 * them all and committed them with ONE sync, so the request still crossed the
 * limit. It also measured the size in characters, so non-ASCII text (2-4 bytes
 * per character in UTF-8) was under-counted.
 *
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { insertResultTable } from '../utils/officeSpike';

const OFFICE_REQUEST_LIMIT = 5 * 1024 * 1024;

afterEach(() => {
  vi.unstubAllGlobals();
});

/**
 * A fake Excel host that measures the payload queued between syncs, the way
 * Office batches every queued write into one request per sync.
 */
function stubExcelHost(dateAnchor = 36526, failRequest = 0) {
  const requestBytes: number[] = [];
  const writtenRows: unknown[][] = [];
  const numberFormats: unknown[][][] = [];
  let pending = 0;
  const queue = (payload: unknown) => {
    pending += new TextEncoder().encode(JSON.stringify(payload)).length;
  };
  const formatByRow: unknown[][] = [];
  const makeRange = (row: number, col: number) => ({
    address: 'Sheet1!A1',
    load: () => {},
    format: { autofitColumns: () => {}, font: { bold: false } },
    set values(v: unknown[][]) {
      queue(v);
      v.forEach((line, i) => {
        const target = writtenRows[row + i] ??= [];
        line.forEach((cell, j) => {
          const format = formatByRow[row + i]?.[col + j];
          target[col + j] = format !== '@' && typeof cell === 'string' && cell !== ''
            && Number.isFinite(Number(cell)) ? Number(cell) : cell;
        });
      });
    },
    set numberFormat(v: unknown[][]) {
      numberFormats.push(v);
      v.forEach((line, i) => {
        const target = formatByRow[row + i] ??= [];
        line.forEach((format, j) => { if (format !== null) target[col + j] = format; });
      });
      queue(v);
    },
    convertToRange: () => {},
  });
  const sheet = {
    getRangeByIndexes: makeRange,
    tables: {
      items: [] as unknown[],
      load: () => {},
      add: () => ({ style: '', getHeaderRowRange: () => ({ format: { font: { bold: false } } }) }),
    },
  };
  vi.stubGlobal('Excel', {
    run: async (cb: (ctx: unknown) => Promise<unknown>) => cb({
      workbook: {
        worksheets: { getItem: () => sheet, getActiveWorksheet: () => sheet },
        functions: { date: () => ({ load: () => {}, value: dateAnchor }) },
      },
      sync: async () => {
        if (pending > 0) requestBytes.push(pending);
        if (failRequest && requestBytes.length === failRequest) throw new Error('Write interrupted');
        pending = 0;
      },
    }),
  });
  return { requestBytes, writtenRows, numberFormats, formatByRow };
}

describe('Bug-10193: insertResultTable commits each chunk in its own request', () => {
  it('a 12 MB non-ASCII extract is sent as several requests, each under the Office limit', async () => {
    const host = stubExcelHost();
    // 3000 rows of 2000 x 'é' (4000 bytes each) plus a formatted number: ~12 MB.
    const rows = Array.from({ length: 3000 }, (_, i) => [`${i}:${'é'.repeat(2000)}`, i + 0.5]);

    const outcome = await insertResultTable(
      ['name', 'amount'], rows, { amount: 'currency' }, false, false,
      { sheetName: 'Sheet1', startRow: 0, startCol: 0 },
    );

    expect(outcome.address).toBe('Sheet1!A1');
    expect(host.requestBytes.length).toBeGreaterThanOrEqual(3);
    for (const bytes of host.requestBytes) {
      expect(bytes).toBeLessThan(OFFICE_REQUEST_LIMIT);
    }
    // Every row landed, in order, below the header.
    expect(host.writtenRows[0]).toEqual(['name', 'amount']);
    expect(host.writtenRows.length).toBe(rows.length + 1);
    expect(host.writtenRows[1]).toEqual(rows[0]);
    expect(host.writtenRows[rows.length]).toEqual(rows[rows.length - 1]);
  });

  it('splits a wide row across columns and preserves values and formats at the insert offset', async () => {
    const host = stubExcelHost();
    const width = 4096;
    const headers = Array.from({ length: width }, (_, i) => `Field ${i}`);
    const small = headers.map(() => '');
    const wide: (string | number | boolean)[] = headers.map(() => `${'😀'.repeat(318)}€`);
    wide[0] = '0042';
    wide[width - 1] = 0.125;
    const startRow = 2;
    const startCol = 3;

    await insertResultTable(
      headers, [small, wide, small], { [headers[width - 1]]: 'percent' },
      false, false, { sheetName: 'Sheet1', startRow, startCol },
    );

    expect(host.requestBytes.every(bytes => bytes < OFFICE_REQUEST_LIMIT)).toBe(true);
    expect(host.writtenRows.slice(startRow).map(row => row.slice(startCol)))
      .toEqual([headers, small, wide, small]);
    expect(host.formatByRow[startRow + 2].slice(startCol))
      .toEqual([...Array(width - 1).fill('@'), '0%']);
  });

  it('a small insert stays one data request', async () => {
    const host = stubExcelHost();
    await insertResultTable(
      ['name', 'amount'], [['a', 1], ['b', 2]], { amount: 'currency' }, false, false,
      { sheetName: 'Sheet1', startRow: 0, startCol: 0 },
    );
    expect(host.requestBytes).toHaveLength(1);
    expect(host.writtenRows).toEqual([['name', 'amount'], ['a', 1], ['b', 2]]);
  });

  it('keeps raw values and applies declared measure formats to inserted cells', async () => {
    // Bug-13145: insertion must use canonical precision and grouping,
    // while the native percent format changes display rather than the ratio.
    const host = stubExcelHost();
    const headers = ['0042', '1E5', 'precise', 'legacy_date'];
    const values = [0.125, 1200, 1.23456, 46024];
    const mixed = [0.25, 3600, '9007199254740993', '2026-01-03'];
    await insertResultTable(
      headers, [values, mixed],
      { '0042': 'percent', '1E5': 'integer', precise: 'decimal_4', legacy_date: 'date' },
      false, false, { sheetName: 'Sheet1', startRow: 0, startCol: 0 },
    );
    expect(host.writtenRows).toEqual([headers, values, mixed]);
    expect(host.numberFormats).toEqual([[
      ['@', '@', '@', '@'],
      ['0%', '#,##0', '#,##0.0000', 'yyyy-mm-dd'],
      ['0%', '#,##0', '@', '@'],
    ]]);
  });

  it('inserts integer dimension members with the precision needed to keep them distinct', async () => {
    const host = stubExcelHost();
    const headers = ['Account ID', 'Balance'];
    const members = [9007199254740989, 9007199254740990, 9007199254740991];
    const balance = 9007199254740991;
    await insertResultTable(
      headers, members.map(member => [member, balance]), { Balance: 'integer' },
      false, false, { sheetName: 'Sheet1', startRow: 0, startCol: 0 },
      undefined, ['numeric', undefined],
    );

    expect(host.writtenRows).toEqual([
      headers, ['9007199254740989', balance], [9007199254740990, balance], ['9007199254740991', balance],
    ]);
    expect(host.numberFormats[0].slice(1)).toEqual([['@', '#,##0'], [null, '#,##0'], ['@', '#,##0']]);
  });

  it.each([['1900', 36526, 45292], ['1904', 35064, 43830]] as const)(
    'writes native dates in a %s workbook and keeps identical identifiers as text',
    async (_system, anchor, jan1) => {
      const host = stubExcelHost(anchor);
      await insertResultTable(
        ['Order date', 'Order code', 'Recorded at'],
        [
          ['2024-01-01', '2024-01-01', '2024-01-02T02:30:00.125+05:30'],
          ['', '0042', '2024-01-01T12:00:00.123456Z'],
          ['2024-02-30', '1E5', ''],
        ],
        undefined, false, false, { sheetName: 'Sheet1', startRow: 0, startCol: 0 },
        undefined, ['date', undefined, 'zoned-timestamp'],
      );

      expect(host.writtenRows[1].slice(0, 2)).toEqual([jan1, '2024-01-01']);
      expect(host.writtenRows[1][2]).toBeCloseTo(jan1 + (21 * 60 * 60 + 0.125) / 86400, 9);
      expect(host.writtenRows.slice(2)).toEqual([
        ['', '0042', '2024-01-01T12:00:00.123456Z'], ['2024-02-30', '1E5', ''],
      ]);
      expect(host.numberFormats[0].slice(1)).toEqual([
        ['yyyy-mm-dd', '@', 'yyyy-mm-dd hh:mm:ss.000'], [null, '@', '@'], ['@', '@', null],
      ]);
    },
  );
});

it('keeps an incomplete warning on the sheet when a later block fails', async () => {
  const host = stubExcelHost(36526, 2);
  const rows = Array.from({ length: 500 }, () => ['x'.repeat(12000)]);
  await expect(insertResultTable(['Product'], rows, {}, false, false,
    { sheetName: 'Sheet1', startRow: 0, startCol: 0 })).rejects.toThrow('Write interrupted');
  expect(host.writtenRows[0][0]).toMatch(/incomplete/i);
});
