import { parseA1Cell, splitA1Address, splitA1Range } from './a1';

/** Represents a rectangular range in a worksheet. */
export interface CellRange {
  /** Sheet name (without quotes). */
  sheet: string;
  /** Zero-based row index of the top-left corner. */
  rowStart: number;
  /** Zero-based column index of the top-left corner. */
  colStart: number;
  /** Number of rows in the range. */
  rowCount: number;
  /** Number of columns in the range. */
  colCount: number;
}

/**
 * Parse an Excel-style range address (e.g., "Sheet1!A1:C10" or "'Sheet 1'!B2")
 * into a CellRange. Returns null if the address cannot be parsed.
 */
export function parseRangeAddress(address: string): CellRange | null {
  const { sheetName: sheet, rangeRef } = splitA1Address(address);
  const [startRef, endRef] = splitA1Range(rangeRef);
  const startCell = parseA1Cell(startRef);
  if (!startCell) return null;
  const endCell = endRef === undefined ? startCell : parseA1Cell(endRef);
  if (!endCell) return null;
  return {
    sheet,
    rowStart: Math.min(startCell.row, endCell.row),
    colStart: Math.min(startCell.col, endCell.col),
    rowCount: Math.abs(endCell.row - startCell.row) + 1,
    colCount: Math.abs(endCell.col - startCell.col) + 1,
  };
}


/**
 * Bug-8344: the ONE occupancy answer for "is this rectangle free to overwrite?".
 *
 * Office.js reports a cell holding `=IF(B1>0,B1,"")` as an EMPTY VALUE, so a
 * probe that reads only the `values` channel calls the cell empty, skips the
 * overwrite confirmation, and destroys the user's formula silently. A cell is
 * occupied when EITHER channel holds anything, so both are consulted here and
 * every overwrite-confirm site calls this instead of writing its own `.some()`
 * — which is how the same class survived at four insert sites after being
 * fixed in `tableRefresh.ts`'s growth-zone probe.
 *
 * Callers MUST `load('values,formulas')`; a range loaded with `values` alone
 * makes the formulas channel unreadable on a real host.
 *
 * Pure (no Excel API calls) so it is unit-testable.
 *
 * @param values   the range's `values` grid, or null when not loaded
 * @param formulas the range's `formulas` grid, or null when not loaded
 */
export function rangeHasContent(
  values: (unknown[] | null)[] | null | undefined,
  formulas: (unknown[] | null)[] | null | undefined,
): boolean {
  if (!values && !formulas) return false;
  const rowCount = Math.max(values?.length ?? 0, formulas?.length ?? 0);
  for (let r = 0; r < rowCount; r++) {
    const valueRow = values?.[r] ?? [];
    const formulaRow = formulas?.[r] ?? [];
    const colCount = Math.max(valueRow.length, formulaRow.length);
    for (let c = 0; c < colCount; c++) {
      const cellValue = valueRow[c];
      if (cellValue !== null && cellValue !== undefined && cellValue !== '') return true;
      const cellFormula = formulaRow[c];
      if (typeof cellFormula === 'string' && cellFormula !== '') return true;
    }
  }
  return false;
}

/**
 * Detect whether two rectangular ranges overlap (same sheet, any cell in common).
 */
export function rangesOverlap(a: CellRange, b: CellRange): boolean {
  // Different sheets never overlap.
  if (a.sheet.toLowerCase() !== b.sheet.toLowerCase()) return false;

  // Check axis-aligned rectangle overlap.
  const aRowEnd = a.rowStart + a.rowCount - 1;
  const bRowEnd = b.rowStart + b.rowCount - 1;
  const aColEnd = a.colStart + a.colCount - 1;
  const bColEnd = b.colStart + b.colCount - 1;

  return !(aRowEnd < b.rowStart || bRowEnd < a.rowStart ||
           aColEnd < b.colStart || bColEnd < a.colStart);
}
