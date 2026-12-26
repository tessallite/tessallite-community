/// <reference types="office-js" />

/**
 * Office.js compatibility spike.
 * Phase 0: runCompatibilitySpike() validates platform support.
 *          Must be executed manually inside an Excel host.
 */

import { strings } from '../i18n/strings';
import { rangeHasContent, rangesOverlap, type CellRange } from './insertGuard';
import { PROVENANCE_FOOTER_ROWS } from './provenanceFooter';
import { formatToExcelFormat, needsNumericFormat } from './excelNumberFormat';
import { excelDateFormat, loadExcelDateAnchor, toExcelDateSerial } from './excelDates';
import { escapeLiteralString } from '@tessallite/shared-ui/utils/spreadsheetLiteral';
import {
  isWorksheetErrorValue,
  worksheetDateTypes,
  type WorksheetCellInput,
  type WorksheetColumnType,
  type WorksheetValue,
} from './dataTypes';
import { writeFormulaWithBindingProbe } from './formulaBindingProbe';
import { excelDecimalNumber, excelNumericDimensionValue } from './measureValues';

export { escapeLiteralString };

/**
 * Excel interprets a string starting with =, +, - or @ as a formula, and a
 * leading tab, CR or LF can hide one (OWASP CSV-injection set); an apostrophe
 * prefix keeps source data literal. This is the one escape rule for every
 * write of source or model text, on the values and the formula channel
 * (Bug-10387, Bug-10620).
 */
/** {@link escapeLiteralString} over every string cell of a 2-D write. */
export function escapeLiteralStrings<T extends string | number | boolean | null>(rows: T[][]): T[][] {
  return rows.map(row =>
    row.map(cell => (typeof cell === 'string' ? (escapeLiteralString(cell) as T) : cell)),
  );
}

export interface WorksheetWriteOptions {
  headers?: string[];
  formatTokens?: readonly (string | undefined)[];
  numberFormats?: readonly (string | undefined)[];
  columnTypes?: readonly (WorksheetColumnType | undefined)[];
  currency?: string | null;
  growth?: { firstRow: number; formats: readonly string[] };
  existingNumberFormats?: 'refresh' | 'overwrite';
}

/** The number format a measure declares: its ready worksheet code, else its token in the model's currency. */
export function declaredNumberFormat(
  numberFormat: string | undefined, token: string | undefined, currency?: string | null,
): string | null {
  return numberFormat ?? (token ? formatToExcelFormat(token, currency) : null);
}

/**
 * Queue a typed worksheet block. Each intermediate chunk gets its own sync;
 * the caller commits the last chunk with its remaining worksheet operations.
 * A null format entry preserves the cell's existing format.
 */
export async function writeWorksheetRows(
  context: Excel.RequestContext,
  sheet: Excel.Worksheet,
  startRow: number,
  startCol: number,
  rows: WorksheetCellInput[][],
  { headers, formatTokens, numberFormats, columnTypes, currency, existingNumberFormats, growth }: WorksheetWriteOptions = {},
): Promise<void> {
  if (!(headers ?? rows[0])?.length) return;

  const dateTypes = worksheetDateTypes(columnTypes);
  const anchor = rows.length > 0 && dateTypes.some(Boolean) ? loadExcelDateAnchor(context) : undefined;
  if (anchor) await context.sync();
  const dateAnchor = anchor?.value;
  const declaredFormats = (headers ?? rows[0]).map((_, index) =>
    declaredNumberFormat(numberFormats?.[index], formatTokens?.[index], currency));
  const dateFormats = dateTypes.map(type => type && excelDateFormat(type));
  // Only fallback formats need a read during overwrite. Refresh also keeps
  // users' existing numeric display formats when a measure declares a format.
  const restoreExisting = (value: WorksheetCellInput | undefined, col: number) =>
    typeof value === 'number'
      && (existingNumberFormats === 'refresh' || (existingNumberFormats === 'overwrite' && !declaredFormats?.[col]));
  const errorCells: Array<{ row: number; col: number; formula: string }> = [];
  const headerOffset = headers ? 1 : 0;
  const formats: (string | null)[][] = [];
  const values: WorksheetValue[][] = rows.map((row, rowIndex) => {
    const rowFormats: (string | null)[] = [];
    formats.push(rowFormats);
    return row.map((value, col) => {
      if (isWorksheetErrorValue(value)) {
        errorCells.push({ row: rowIndex + headerOffset, col, formula: '=NA()' });
        rowFormats.push('General');
        return '';
      }
      const type = dateTypes[col];
      const numericDimension = columnTypes?.[col] === 'numeric';
      if (typeof value === 'string' && value !== '') {
        const serial = type && dateAnchor !== undefined ? toExcelDateSerial(value, type, dateAnchor) : undefined;
        if (serial !== undefined) {
          rowFormats.push(dateFormats[col] ?? null);
          return serial;
        }
        if (numericDimension) value = excelDecimalNumber(value) ?? value;
      } else if (numericDimension && typeof value === 'number') {
        value = excelNumericDimensionValue(value);
      }
      if (typeof value === 'string' && value !== '') {
        rowFormats.push('@');
        return escapeLiteralString(value);
      }
      const declared = existingNumberFormats === 'refresh' && typeof value !== 'number' ? null : declaredFormats?.[col];
      rowFormats.push(declared ?? (restoreExisting(value, col) ? 'General' : null));
      return value;
    });
  });
  if (headers) {
    values.unshift(headers.map(escapeLiteralString));
    formats.unshift(headers.map(() => '@'));
  }

  const width = values[0].length;
  if (width === 0) return;
  // Reading full format codes also has a response limit. Reserve room for
  // up to 255 characters per format, including worst-case JSON escaping.
  const maxCells = existingNumberFormats ? 2048 : Infinity;
  const maxRows = Math.max(1, Math.floor(maxCells / width));
  const rowSizes = values.map((row, index) => jsonBytes(row) + jsonBytes(formats[index]) + 2);
  // A multi-request write may stop after any sync. Keep an unmistakable
  // warning in the locked header until every data block has committed.
  const stagedHeader = headers && (values.length > maxRows || width > maxCells ||
    rowSizes.reduce((total, bytes) => total + bytes, 0) > WORKSHEET_MATRIX_BUDGET);
  const firstHeader = values[0][0];
  if (stagedHeader) values[0][0] = strings.toasts.incompleteTable;
  let pending = false;
  for (const [rowStart, rowEnd] of splitBySize(rowSizes, maxRows)) {
    const wide = rowSizes[rowStart] > WORKSHEET_MATRIX_BUDGET || width > maxCells;
    const columns = wide
      ? splitBySize(values[rowStart].map((value, col) =>
        jsonBytes(value) + jsonBytes(formats[rowStart][col]) + 2,
      ), maxCells)
      : [[0, width]];
    for (const [colStart, colEnd] of columns) {
      const chunk = values.slice(rowStart, rowEnd).map(row => wide ? row.slice(colStart, colEnd) : row);
      const chunkFormats = formats.slice(rowStart, rowEnd).map(row => wide ? row.slice(colStart, colEnd) : row);
      const range = sheet.getRangeByIndexes(startRow + rowStart, startCol + colStart,
        rowEnd - rowStart, colEnd - colStart);
      const shouldRestore = (i: number, j: number) => {
        const col = colStart + j;
        const original = rows[rowStart + i - (headers ? 1 : 0)]?.[col];
        return restoreExisting(columnTypes?.[col] === 'numeric' ? chunk[i][j] : original, col);
      };
      const checkExistingFormats = existingNumberFormats && chunk.some((row, i) => row.some(
        (_, j) => shouldRestore(i, j),
      ));
      if (checkExistingFormats) {
        range.load('numberFormat');
        // A sync can commit the previous block while reading the next one.
        await context.sync();
        const existingFormats = range.numberFormat;
        chunk.forEach((row, i) => row.forEach((_, j) => {
          if (!shouldRestore(i, j)) return;
          if (growth && rowStart + i >= growth.firstRow) {
            const inherited = growth.formats[colStart + j];
            if (inherited && inherited !== 'General' && !needsNumericFormat(inherited)) {
              chunkFormats[i][j] = inherited;
            }
          } else if (!needsNumericFormat(existingFormats?.[i]?.[j])) {
            chunkFormats[i][j] = null;
          }
        }));
      } else if (pending) {
        await context.sync();
      }
      const chunkErrors = errorCells.filter(
        cell => cell.row >= rowStart && cell.row < rowEnd && cell.col >= colStart && cell.col < colEnd,
      );
      if (chunkFormats.some(row => row.some(format => format !== null))) {
        range.numberFormat = chunkFormats;
      }
      range.values = chunk;
      for (const cell of chunkErrors) {
        const targetCell = (rowEnd - rowStart === 1 && colEnd - colStart === 1)
          ? range
          : sheet.getRangeByIndexes(startRow + cell.row, startCol + cell.col, 1, 1);
        writeFormulaWithBindingProbe(targetCell, cell.formula);
      }
      pending = true;
    }
  }
  if (stagedHeader) {
    await context.sync();
    sheet.getRangeByIndexes(startRow, startCol, 1, 1).values = [[firstHeader]];
  }
}

export interface CompatibilityMatrix {
  host: string;
  platform: string;
  insertTable: boolean | string;
  insertChart: boolean | string;
  localPivotTable: boolean | string;
  cubeFormulas: boolean | string;
  createXmlaConnection: boolean | string;
  readSelectedCubeFormula: boolean | string;
  readActiveCell: boolean | string;
  getActiveCellAddress: boolean | string;
  detectWorkbookConnections: boolean | string;
  notes: string;
}

const defaultMatrix: Omit<CompatibilityMatrix, 'host' | 'platform'> = {
  insertTable: 'untested',
  insertChart: 'untested',
  localPivotTable: 'untested',
  cubeFormulas: 'untested',
  createXmlaConnection: 'untested',
  readSelectedCubeFormula: 'untested',
  readActiveCell: 'untested',
  getActiveCellAddress: 'untested',
  detectWorkbookConnections: 'untested',
  notes: '',
};

export function detectHost(): { host: string; platform: string } {
  const host = String(Office.context?.host || 'unknown');
  const platform = String(Office.context?.platform || 'unknown');
  return { host, platform };
}

/**
 * Bug-6737 (REOPENED): the table insert has TWO commit points inside a single
 * Excel.run. The first sync commits cell data + formatting; the second sync
 * commits the Excel table object (filter dropdowns, alternating row colors,
 * header styling). If the second sync fails (e.g., the range overlaps an
 * existing table object -- Bug-6736), the data is already visible but the
 * function threw, propagating as "Insert failed" to the caller.
 *
 * Fix: return { address, tableObjectFailed } so the caller knows the data
 * was written even if the table object step failed. The table object is
 * cosmetic (filter dropdowns, alternating rows); the data values are the
 * user's primary concern.
 */
export interface InsertResultTableOutcome {
  address: string | null;
  tableObjectFailed: boolean;
  sheetProtected?: boolean;
  /** Ids of overlapped tables converted to plain ranges; their records are debris. */
  convertedTableIds: string[];
}

/**
 * Bug-7397 R6: a PINNED write target. When supplied, insertResultTable writes
 * to exactly this sheet + start cell and NEVER re-reads the selection or the
 * active worksheet. The caller (doInsertAndTag) resolves this target and the
 * table lock key from ONE host sample, so the location that is locked is the
 * location that is written -- closing the two-sample TOCTOU the deep-review
 * reproduced (a selection move, or a concurrent chart/pivot insert activating
 * a different sheet, between the anchor pre-read and the write).
 */
export interface PinnedInsertTarget {
  sheetName: string;
  startRow: number;
  startCol: number;
}

export async function insertResultTable(
  headers: string[],
  rows: WorksheetCellInput[][],
  formatTokens?: Record<string, string>,
  useActiveCell?: boolean,
  /**
   * Bug-6735 / R1 Finding 1: when the user confirms the overwrite prompt,
   * the retry must position at the same active cell WITHOUT re-checking
   * for existing data (which would throw OVERWRITE_WARNING again in an
   * infinite loop). `forceOverwrite` = true means "use active cell, skip
   * the data check". Previously the retry passed `useActiveCell=false`,
   * which silently relocated the table to (0,0) / A1.
   */
  forceOverwrite?: boolean,
  // Bug-7397 R6: the pinned write location (see PinnedInsertTarget). Required
  // for the exclusion guarantee; the legacy self-resolving path is kept only
  // for the Excel-undefined / no-target degraded case.
  pinnedTarget?: PinnedInsertTarget,
  // Bug-7189 / Bug-6660: the model's currency (ISO 4217) for `currency`
  // measures; absent = the built-in default.
  currency?: string | null,
  columnTypes?: readonly (WorksheetColumnType | undefined)[],
  numberFormats?: Record<string, string>,
): Promise<InsertResultTableOutcome> {
  let savedAddress: string | null = null;
  let tableObjectFailed = false;
  let sheetProtected = false;
  const convertedTableIds: string[] = [];

  await Excel.run(async (context) => {
    // Bug-7397 R6: target the PINNED sheet by name (not getActiveWorksheet), so
    // a concurrent op that changes the active sheet after the caller resolved
    // the lock key cannot redirect this write to a different sheet than the
    // one the lock protects.
    const sheet = pinnedTarget
      ? context.workbook.worksheets.getItem(pinnedTarget.sheetName)
      : context.workbook.worksheets.getActiveWorksheet();

    // Check the actual write target, including a confirmed overwrite.
    if (sheet.protection) {
      sheet.protection.load('protected');
      await context.sync();
      if (sheet.protection.protected) {
        sheetProtected = true;
        return;
      }
    }

    let startRow = pinnedTarget ? pinnedTarget.startRow : 0;
    let startCol = pinnedTarget ? pinnedTarget.startCol : 0;

    if (useActiveCell || forceOverwrite) {
      if (!pinnedTarget) {
        // Legacy self-resolving path (no pinned target available).
        const activeRange = context.workbook.getSelectedRange();
        activeRange.load(['rowIndex', 'columnIndex', 'values']);
        await context.sync();
        startRow = activeRange.rowIndex;
        startCol = activeRange.columnIndex;
      }

      if (!forceOverwrite) {
        // FR-03: the occupancy check must cover the FULL mutation footprint
        // including the provenance footer row. Without it, existing content
        // in the footer position is destroyed without consent.
        const checkHeight = rows.length + 1 + PROVENANCE_FOOTER_ROWS;
        const targetRange = sheet.getRangeByIndexes(startRow, startCol, checkHeight, headers.length);
        // Bug-8344: the fifth site of the same occupancy class. A values-only
        // probe reads a cell holding `=IF(B1>0,B1,"")` as empty and drops the
        // OVERWRITE_WARNING, destroying the formula. Both channels, through the
        // one shared helper — the reason the helper exists rather than a
        // per-site `.some()`.
        targetRange.load('values,formulas');
        await context.sync();

        const hasExistingData = rangeHasContent(
          targetRange.values as unknown[][], targetRange.formulas as unknown[][],
        );

        if (hasExistingData) {
          throw new Error('OVERWRITE_WARNING');
        }
      }
    }

    const colCount = headers.length;

    // Phase 1: commit typed values while the caller's insert lock is held.
    const range = sheet.getRangeByIndexes(startRow, startCol, rows.length + 1, colCount);
    range.load('address');
    await writeWorksheetRows(context, sheet, startRow, startCol, rows, {
      headers, formatTokens: headers.map(header => formatTokens?.[header]),
      numberFormats: headers.map(header => numberFormats?.[header]), currency, columnTypes,
      existingNumberFormats: forceOverwrite ? 'overwrite' : undefined,
    });
    range.format.autofitColumns();
    await context.sync();
    savedAddress = range.address;

    // Phase 2: create the Excel table object (non-critical cosmetic step).
    // Bug-6737 (REOPENED): if tables.add fails (e.g., overlapping an
    // existing table -- Bug-6736, or any host-specific limitation), the
    // data values are already committed. The table object adds filter
    // dropdowns and alternating row styling but is not required for the
    // data to be correct and usable.
    //
    // Bug-6736: detect and remove any existing table object overlapping the
    // target range before calling tables.add, so a re-insert onto the same
    // region cleanly replaces the previous table instead of leaving a
    // half-mutated sheet. sheet.tables.items is loaded and checked for
    // overlap; any overlapping table is deleted before the new one is
    // created. If deletion or detection itself fails, fall through to the
    // original catch (cosmetic-only failure).
    try {
      const tableRange = sheet.getRangeByIndexes(startRow, startCol, rows.length + 1, colCount);

      // Attempt to clear any overlapping table objects first.
      // Bug-6736 R1 Finding 5: reuse the pure, unit-tested rangesOverlap()
      // from insertGuard.ts instead of hand-rolling rectangle math inline.
      try {
        sheet.tables.load('items');
        await context.sync();
        const targetCellRange: CellRange = {
          sheet: '',
          rowStart: startRow,
          colStart: startCol,
          rowCount: rows.length + 1,
          colCount,
        };
        for (const existingTable of sheet.tables.items) {
          const existingRange = existingTable.getRange();
          existingRange.load(['rowIndex', 'columnIndex', 'rowCount', 'columnCount']);
          await context.sync();
          const existingCellRange: CellRange = {
            sheet: '',
            rowStart: existingRange.rowIndex,
            colStart: existingRange.columnIndex,
            rowCount: existingRange.rowCount,
            colCount: existingRange.columnCount,
          };
          if (rangesOverlap(targetCellRange, existingCellRange)) {
            // Bug-6736 R1 Finding 1: Table.delete() removes the table AND
            // clears its underlying cell data. Since Phase 1 already wrote
            // new values into this range, delete() would destroy them.
            // convertToRange() removes only the table object (filters,
            // alternating row styling) while preserving cell values.
            existingTable.convertToRange();
            await context.sync();
            convertedTableIds.push(existingTable.id);
          }
        }
      } catch {
        // Detection/deletion failed — proceed with the tables.add attempt.
        // The worst case is the original Bug-6736 behavior (caught below).
      }

      const table = sheet.tables.add(tableRange, true);
      table.style = 'TableStyleMedium2';
      table.getHeaderRowRange().format.font.bold = true;
      await context.sync();
    } catch {
      tableObjectFailed = true;
    }
  });

  return { address: savedAddress, tableObjectFailed, convertedTableIds, ...(sheetProtected ? { sheetProtected: true } : {}) };
}

/**
 * UTF-8 byte length of a string, without allocating an encoded copy. A
 * surrogate pair (two UTF-16 units) is four bytes: two per unit.
 */
function jsonBytes(value: unknown): number {
  const text = JSON.stringify(value);
  let bytes = 0;
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code < 0x80) bytes += 1;
    else if (code < 0x800) bytes += 2;
    else if (code >= 0xd800 && code <= 0xdfff) bytes += 2;
    else bytes += 3;
  }
  return bytes;
}

/**
 * FR-06 / Bug-10193: Excel on the web rejects a request over ~5 MB. Data
 * writes (insert and refresh, Bug-10612) are chunked to stay under this many
 * UTF-8 bytes per context.sync().
 */
export const MAX_REQUEST_CHUNK_BYTES = 4 * 1024 * 1024;

// Both matrices have an outer array. Column slices also have a single row
// wrapper in each matrix. Reserving all eight brackets works for both axes.
const WORKSHEET_MATRIX_BUDGET = MAX_REQUEST_CHUNK_BYTES - 8;

function* splitBySize(sizes: number[], maxItems: number): Generator<[number, number]> {
  let start = 0;
  let bytes = 0;
  for (const [index, size] of sizes.entries()) {
    if (index > start && (bytes + size > WORKSHEET_MATRIX_BUDGET || index - start >= maxItems)) {
      yield [start, index];
      start = index;
      bytes = 0;
    }
    bytes += size;
  }
  if (sizes.length > start) yield [start, sizes.length];
}

export async function readActiveCell(): Promise<{
  address: string; value: unknown; formula: string;
}> {
  return await Excel.run(async (context) => {
    const range = context.workbook.getSelectedRange();
    range.load(['address', 'values', 'formulas']);
    await context.sync();
    return {
      address: range.address,
      value: range.values[0]?.[0] ?? null,
      formula: (range.formulas[0]?.[0] as string) || '',
    };
  });
}

// F-025-14: the prefix of the disposable worksheet the spike writes into. A
// unique suffix is appended per run so a re-run never collides with leftover
// state, and the sheet is always deleted in a finally block.
const SPIKE_SHEET_PREFIX = '__TessalliteSpike';

/**
 * Probe table/chart/formula support inside a single throwaway worksheet, then
 * delete it. F-025-14: the spike used to write a TestCol1/TestCol2 table at A1
 * of the ACTIVE sheet, drop a chart, add a "Local Pivot" sheet, and overwrite
 * the selected cell — destroying real user data with no warning or cleanup.
 * Every probe now targets a dedicated hidden sheet that is removed afterwards,
 * so the user's workbook content and selection are never touched.
 */
async function probeInTempSheet(): Promise<Partial<CompatibilityMatrix>> {
  const sheetName = `${SPIKE_SHEET_PREFIX}_${Date.now()}`;
  const partial: Partial<CompatibilityMatrix> = {};

  await Excel.run(async (context) => {
    const sheet = context.workbook.worksheets.add(sheetName);
    try {
      sheet.visibility = Excel.SheetVisibility.hidden;
      await context.sync();

      // insertTable — write headers + rows into the temp sheet and add a table.
      try {
        const range = sheet.getRangeByIndexes(0, 0, 3, 2);
        range.values = [['TestCol1', 'TestCol2'], ['a', 1], ['b', 2]];
        const table = sheet.tables.add(sheet.getRangeByIndexes(0, 0, 3, 2), true);
        table.style = 'TableStyleMedium2';
        await context.sync();
        partial.insertTable = true;
      } catch (e) { partial.insertTable = `failed: ${(e as Error).message}`; }

      // insertChart — chart off the temp data range.
      try {
        const dataRange = sheet.getRangeByIndexes(0, 0, 3, 2);
        sheet.charts.add(Excel.ChartType.columnClustered, dataRange, Excel.ChartSeriesBy.auto);
        await context.sync();
        partial.insertChart = true;
      } catch (e) { partial.insertChart = `failed: ${(e as Error).message}`; }

      // cubeFormulas — write a CUBEVALUE into a temp-sheet cell.
      try {
        sheet.getRangeByIndexes(5, 0, 1, 1).formulas = [['=CUBEVALUE("Connection","[Measures].[Test]")']];
        await context.sync();
        partial.cubeFormulas = true;
      } catch (e) { partial.cubeFormulas = `failed: ${(e as Error).message}`; }
    } finally {
      // Always remove the disposable sheet, even if a probe threw.
      sheet.delete();
      await context.sync();
    }
  });

  return partial;
}

export async function runCompatibilitySpike(): Promise<CompatibilityMatrix> {
  const { host, platform } = detectHost();
  const result: CompatibilityMatrix = { host, platform, ...defaultMatrix };

  // F-025-14: all workbook-mutating probes run inside a throwaway sheet that is
  // deleted afterwards — they no longer touch the active sheet or selection.
  try {
    const tempResults = await probeInTempSheet();
    Object.assign(result, tempResults);
  } catch (e) {
    const msg = `failed: ${(e as Error).message}`;
    result.insertTable = result.insertTable === 'untested' ? msg : result.insertTable;
    result.insertChart = result.insertChart === 'untested' ? msg : result.insertChart;
    result.cubeFormulas = result.cubeFormulas === 'untested' ? msg : result.cubeFormulas;
  }

  // localPivotTable requires a real source range; probing it would either need
  // a persisted source or create a "Local Pivot" sheet in the user's workbook.
  // Reported as untested rather than mutating the workbook to find out.
  result.localPivotTable = 'untested (skipped: would add a worksheet)';

  // Read-only probes are safe against the active selection.
  try {
    const cell = await readActiveCell();
    result.readActiveCell = true;
    result.getActiveCellAddress = true;
    result.readSelectedCubeFormula = typeof cell.formula === 'string';
  } catch (e) {
    result.readActiveCell = `failed: ${(e as Error).message}`;
    result.getActiveCellAddress = `failed: ${(e as Error).message}`;
    result.readSelectedCubeFormula = `failed: ${(e as Error).message}`;
  }

  // F-025-18: workbook.connections is not a released Office.js API; do not probe
  // it by mutating the workbook. Report as unsupported in this host.
  result.createXmlaConnection = 'unsupported (no Office.js workbook.connections API)';
  result.detectWorkbookConnections = 'unsupported (no Office.js workbook.connections API)';

  return result;
}
