import { isNumericType, normalizeTypeToken } from "@tessallite/shared-ui/utils/dataType";
import { excelDecimalNumber, tableCellValue } from "@tessallite/shared-ui/utils/spreadsheetLiteral";
import type { PivotColumnMeasure } from "../measureColumns";
import ExcelJS from "exceljs";
import type { Measure } from "../../../../api/types";
import { cellLookupKey, cellMeasureValue, memberIdentity } from "../pivot";
import { exportMemberLabels } from "./memberLabels";
import { totalHeadings } from "./totalHeadings";
import type { PivotModel } from "../types";
import type { TotalsModel } from "../totals";
import { csvSafeCell } from "../../../../utils/sanitize";
import { measureFormatToExcel } from "@tessallite/shared-ui/utils/excelNumberFormat";
import { parseExactDecimal } from "../../../../utils/exactDecimal";

type WorksheetValue = string | number | boolean | Date | null;

function guardCell(v: WorksheetValue): WorksheetValue {
  // Exact numeric text is deliberately a worksheet text cell when Excel's
  // numeric channel cannot preserve it. It is not a formula expression.
  if (typeof v === "string" && !v.startsWith("+") && parseExactDecimal(v)) return v;
  return typeof v === "string" ? csvSafeCell(v) : v;
}

function guardCells(
  cells: WorksheetValue[],
): WorksheetValue[] {
  return cells.map(guardCell);
}

export interface XlsxExportLabels {
  worksheetName?: string;
  subtotalSuffix?: string;
  grandTotal?: string;
  // Heading note for totals added up in the browser rather than by the query router.
  browserTotals?: string;
  // Bug-12113: captions for the NULL and empty-text members.
  nullMember?: string;
  emptyMember?: string;
}

export interface XlsxOptions {
  // F-019-08: extra column measures, so the workbook carries every measure
  // on the grid (one value column per measure per cell), not just the first.
  extraMeasures?: Measure[];
  // Totals for the first measure (kept for back-compat).
  totals?: TotalsModel | null;
  // F-019-08: per-measure totals keyed by measure.name.
  allTotals?: Map<string, TotalsModel | null> | null;
  showSubtotals?: boolean;
  showGrandTotals?: boolean;
  memberKeys?: boolean;
  // F-019-08: the grid's current sorted row/column order, so the workbook
  // honours the user's header-click sort.
  rowKeyOrder?: string[][];
  colKeyOrder?: string[][];
  // Localized labels for exported worksheet and totals.
  labels?: XlsxExportLabels;
  // Bug-7189 / Bug-6660: the model's currency (Model.display_currency).
  currency?: string | null;
}

// Use the same precision boundary for measure values and numeric members.
function rawToCell(v: unknown, numeric: boolean): WorksheetValue {
  if (v == null) return null;
  if (typeof v === "symbol") return "—";
  if (typeof v === "boolean") return v;
  if (v instanceof Date) return v.toISOString();
  const text = String(v);
  return numeric ? excelDecimalNumber(text) ?? text : text;
}

type DisplayCol =
  | { kind: "data"; ck: string[]; ckIndex: number }
  | { kind: "subtotalCol"; head: string }
  | { kind: "grandCol" };

export async function pivotToXlsx(
  pivot: PivotModel,
  measure: Measure,
  opts?: XlsxOptions,
): Promise<Blob> {
  const lb = opts?.labels ?? {};
  const lbSubtotal = lb.subtotalSuffix ?? "Total";
  const lbGrand = lb.grandTotal ?? "Grand Total";
  const cap = exportMemberLabels(lb, opts?.memberKeys, pivot.columnTypes);
  function memberCell(key: string, column: string): WorksheetValue {
    if (opts?.memberKeys) return cap(key, column);
    const { type, value } = memberIdentity(key);
    if (!value) return cap(key, column);
    const declared = tableCellValue(pivot.columnTypes, column);
    if (type === "number" || isNumericType(declared)) return rawToCell(value, true);
    if (type === "boolean") return value === "true";
    if (type === "date" || (normalizeTypeToken(declared) === "DATE" && /^\d{4}-\d{2}-\d{2}$/.test(value))) {
      const date = new Date(value);
      // Excel's 1900 calendar is offset before March. Preserve earlier dates as text.
      if (date >= new Date("1900-03-01") && date.getUTCFullYear() <= 9999 &&
          (type === "date" || date.toISOString().slice(0, 10) === value)) return date;
    }
    return cap(key, column);
  }

  const wb = new ExcelJS.Workbook();
  const ws = wb.addWorksheet(lb.worksheetName ?? "Pivot");

  const allMeasures: Measure[] = [measure, ...(opts?.extraMeasures ?? [])];
  const numericMeasures = new Set(allMeasures.filter((m: Measure & Partial<PivotColumnMeasure>) => {
    const declared = tableCellValue(pivot.columnTypes, m.name);
    if (declared) return isNumericType(declared);
    const agg = (m._agg || m.default_agg || "").toUpperCase();
    return agg === "COUNT" || agg === "COUNT_DISTINCT" || !m.data_type || isNumericType(m.data_type);
  }));
  const measureCell = (m: Measure, value: unknown) => rawToCell(value, numericMeasures.has(m));
  const measureCount = allMeasures.length;
  const multiMeasure = measureCount > 1;

  const { rowCols, colCols, rowLabels, byKey } = pivot;
  const colKeys = opts?.colKeyOrder ?? pivot.colKeys;
  const rowKeys = opts?.rowKeyOrder ?? pivot.rowKeys;
  const hasCols = colCols.length > 0;
  // Bug-6285: exported row-dimension headers use business display names.
  const rowHead = (i: number): string => rowLabels[i] ?? rowCols[i];

  // Bug-6272: build maps from serialized row/col key to the ORIGINAL index in
  // pivot.rowKeys / pivot.colKeys. The totals arrays are indexed by the
  // original pivot order; after a header-click sort, the output order differs.
  // Without these maps the export writes the wrong row's/column's totals.
  const originalRowIndex = new Map<string, number>();
  for (let i = 0; i < pivot.rowKeys.length; i++) {
    originalRowIndex.set(JSON.stringify(pivot.rowKeys[i]), i);
  }
  const originalColIndex = new Map<string, number>();
  for (let i = 0; i < pivot.colKeys.length; i++) {
    originalColIndex.set(JSON.stringify(pivot.colKeys[i]), i);
  }
  // F-019-08: per-measure totals; fall back to the legacy single-measure map.
  const allTotals: Map<string, TotalsModel | null> | null =
    opts?.allTotals ?? (opts?.totals ? new Map([[measure.name, opts.totals]]) : null);
  const showSubtotals = opts?.showSubtotals ?? false;
  const showGrandTotals = opts?.showGrandTotals ?? false;

  const totalsFor = (m: Measure): TotalsModel | null => allTotals?.get(m.name) ?? null;
  // A column without a format shows its raw value in the grid, so also in Excel.
  const numFmtOf = (m: Measure) => !m.format ? "General"
    : m.format_presentation?.excel_pattern ?? measureFormatToExcel(m.format, opts?.currency);

  const headerFill: ExcelJS.FillPattern = {
    type: "pattern",
    pattern: "solid",
    fgColor: { argb: "FF4472C4" },
  };
  const headerFont: Partial<ExcelJS.Font> = {
    bold: true,
    color: { argb: "FFFFFFFF" },
    size: 11,
  };
  const totalFill: ExcelJS.FillPattern = {
    type: "pattern",
    pattern: "solid",
    fgColor: { argb: "FFE2EFDA" },
  };
  const totalFont: Partial<ExcelJS.Font> = { bold: true, size: 11 };

  // Display columns matching the grid's column model.
  const displayCols: DisplayCol[] = [];
  const hasTotals = Boolean(allTotals && allTotals.size);
  const colSubtotalsActive = showSubtotals && hasTotals && colCols.length > 1;
  const rowSubtotalsActive = showSubtotals && hasTotals && rowCols.length >= 2;
  const grandActive = showGrandTotals && hasTotals && (hasCols || rowCols.length > 0);
  const headings = totalHeadings({
    measures: allMeasures,
    totalsFor,
    totalsShown: colSubtotalsActive || rowSubtotalsActive || grandActive,
    hasMeasureHeadings: multiMeasure || !hasCols,
    note: lb.browserTotals ?? "totals added up in browser",
  });

  if (hasCols) {
    const colHeads: string[] = [];
    const seenColHeads = new Set<string>();
    for (const ck of colKeys) {
      const h = ck[0] ?? "";
      if (!seenColHeads.has(h)) {
        seenColHeads.add(h);
        colHeads.push(h);
      }
    }
    for (const head of colHeads) {
      colKeys.forEach((ck) => {
        if ((ck[0] ?? "") === head) {
          const ckIndex = originalColIndex.get(JSON.stringify(ck)) ?? 0;
          displayCols.push({ kind: "data", ck, ckIndex });
        }
      });
      if (colSubtotalsActive) displayCols.push({ kind: "subtotalCol", head });
    }
  } else {
    displayCols.push({ kind: "data", ck: [], ckIndex: 0 });
  }
  if (grandActive) displayCols.push({ kind: "grandCol" });

  // Number of header rows: one per col level, plus one measure row when multi.
  const headerRowCount = hasCols
    ? colCols.length + (multiMeasure ? 1 : 0)
    : 1;

  function formatMemberDate(cell: ExcelJS.Cell) {
    if (cell.value instanceof Date) {
      cell.numFmt = cell.value.toISOString().endsWith("T00:00:00.000Z")
        ? "yyyy-mm-dd" : 'yyyy-mm-dd"T"hh:mm:ss.000"Z"';
    }
  }

  // Column headers.
  if (hasCols) {
    for (let lvl = 0; lvl < colCols.length; lvl++) {
      const cells: WorksheetValue[] = [];
      for (let i = 0; i < rowCols.length; i++) cells.push(lvl === 0 ? rowHead(i) : "");
      for (const dc of displayCols) {
        const label =
          dc.kind === "data"
            ? memberCell(dc.ck[lvl] ?? "", colCols[lvl])
            : lvl === 0
              ? headings.total(dc.kind === "subtotalCol" ? `${cap(dc.head, colCols[0])} ${lbSubtotal}` : lbGrand)
              : "";
        cells.push(label);
        for (let s = 1; s < measureCount; s++) cells.push("");
      }
      const row = ws.addRow(guardCells(cells));
      row.eachCell((cell) => {
        formatMemberDate(cell);
        cell.fill = headerFill;
        cell.font = headerFont;
        cell.alignment = { horizontal: "center" };
      });
    }
    if (multiMeasure) {
      const cells: string[] = rowCols.map(() => "");
      for (const _dc of displayCols) {
        for (const m of allMeasures) cells.push(headings.measure(m));
      }
      const row = ws.addRow(guardCells(cells));
      row.eachCell((cell) => {
        cell.fill = headerFill;
        cell.font = headerFont;
        cell.alignment = { horizontal: "center" };
      });
    }
  } else {
    const grandHeads = multiMeasure ? allMeasures.map(headings.measure) : [headings.total(lbGrand)];
    const cells = [
      ...rowCols.map((_, i) => rowHead(i)), ...allMeasures.map(headings.measure), ...(grandActive ? grandHeads : []),
    ];
    const row = ws.addRow(guardCells(cells));
    row.eachCell((cell) => {
      cell.fill = headerFill;
      cell.font = headerFont;
      cell.alignment = { horizontal: "center" };
    });
  }

  // Apply per-measure number formats to a data/total value row.
  function applyValueFormats(row: ExcelJS.Row) {
    let col = rowCols.length + 1;
    for (const _dc of displayCols) {
      for (const m of allMeasures) {
        const cell = row.getCell(col);
        if (typeof cell.value === "number") cell.numFmt = numFmtOf(m);
        col++;
      }
    }
  }

  // Group rows by first element for row subtotals.
  const rowHeads: string[] = [];
  const rowGroupMap = new Map<string, string[][]>();
  const seenHeads = new Set<string>();
  for (const rk of rowKeys) {
    const h = rk[0] ?? "";
    if (!seenHeads.has(h)) {
      seenHeads.add(h);
      rowHeads.push(h);
    }
    const arr = rowGroupMap.get(h) ?? [];
    arr.push(rk);
    rowGroupMap.set(h, arr);
  }

  let dataRowOrdinal = 0;
  function addDataRow(rk: string[]) {
    // Bug-6272: resolve the row key back to its original pivot index so that
    // grandCol and colSubtotals look up the correct row's totals after sorting.
    const origIdx = originalRowIndex.get(JSON.stringify(rk)) ?? 0;
    const cells: WorksheetValue[] = rk.map((key, i) => memberCell(key, rowCols[i]));
    for (const dc of displayCols) {
      for (const m of allMeasures) {
        const totals = totalsFor(m);
        if (dc.kind === "data") {
          const cell = byKey.get(cellLookupKey(rk, dc.ck));
          cells.push(measureCell(m, cellMeasureValue(cell, m.name, measure.name)));
        } else if (dc.kind === "subtotalCol") {
          cells.push(measureCell(m, totals?.colSubtotals.get(dc.head)?.[origIdx] ?? null));
        } else {
          cells.push(measureCell(m, totals?.grandCol[origIdx] ?? null));
        }
      }
    }
    const row = ws.addRow(guardCells(cells));
    for (let i = 1; i <= rk.length; i++) formatMemberDate(row.getCell(i));
    applyValueFormats(row);
    if (dataRowOrdinal % 2 === 0) {
      const banded: ExcelJS.FillPattern = {
        type: "pattern",
        pattern: "solid",
        fgColor: { argb: "FFD9E2F3" },
      };
      row.eachCell((cell) => {
        cell.fill = banded;
      });
    }
    dataRowOrdinal++;
  }

  function addRowSubtotalRow(head: string) {
    const cells: WorksheetValue[] = rowCols.map((_, i) =>
      i === 0 ? headings.total(`${cap(head, rowCols[0])} ${lbSubtotal}`) : "",
    );
    for (const dc of displayCols) {
      for (const m of allMeasures) {
        const totals = totalsFor(m);
        const rowSubs = totals?.rowSubtotals.get(head);
        if (dc.kind === "data") {
          cells.push(measureCell(m, rowSubs?.[dc.ckIndex] ?? null));
        } else if (dc.kind === "subtotalCol") {
          cells.push(measureCell(m, totals?.crossSubtotals.get(cellLookupKey([head], [dc.head])) ?? null));
        } else {
          cells.push(measureCell(m, totals?.rowSubtotalGrand.get(head) ?? null));
        }
      }
    }
    const row = ws.addRow(guardCells(cells));
    row.eachCell((cell) => {
      cell.fill = totalFill;
      cell.font = totalFont;
    });
    applyValueFormats(row);
  }

  for (const head of rowHeads) {
    for (const rk of rowGroupMap.get(head) ?? []) {
      addDataRow(rk);
    }
    if (rowSubtotalsActive) addRowSubtotalRow(head);
  }

  // Grand total row.
  if (grandActive) {
    const cells: WorksheetValue[] = rowCols.map((_, i) =>
      i === 0 ? headings.total(lbGrand) : "",
    );
    for (const dc of displayCols) {
      for (const m of allMeasures) {
        const totals = totalsFor(m);
        if (dc.kind === "data") {
          cells.push(measureCell(m, totals?.grandRow[dc.ckIndex] ?? null));
        } else if (dc.kind === "subtotalCol") {
          cells.push(measureCell(m, totals?.colSubtotalGrand.get(dc.head) ?? null));
        } else {
          cells.push(measureCell(m, totals?.grandGrand ?? null));
        }
      }
    }
    const row = ws.addRow(guardCells(cells));
    row.eachCell((cell) => {
      cell.fill = totalFill;
      cell.font = totalFont;
    });
    applyValueFormats(row);
  }

  const totalColCount = rowCols.length + displayCols.length * measureCount;
  for (let c = 1; c <= totalColCount; c++) {
    const col = ws.getColumn(c);
    col.width = Math.max(12, (col.header?.toString().length ?? 0) + 4);
  }

  ws.views = [{ state: "frozen", ySplit: headerRowCount, xSplit: rowCols.length }];

  const buffer = await wb.xlsx.writeBuffer();
  return new Blob([buffer], {
    type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  });
}
