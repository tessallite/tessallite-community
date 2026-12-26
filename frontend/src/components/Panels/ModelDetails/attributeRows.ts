import ExcelJS from "exceljs";
import { csvSafeCell } from "../../../utils/sanitize";
import type {
  ModelTable,
  TableAttribute,
} from "../../../api/types_domains/sources_schema";
import type { GlossaryEntry } from "../../../api/types_domains/aggregates_pockets";
import type { Dimension, Measure } from "../../../api/types_domains/dimensions";
import { isCalculatedMeasure, isTimeVariantMeasure } from "@tessallite/shared-ui/utils/measureKind";

/**
 * One row in the Model Details attribute table. `id` is the underlying
 * attribute identifier — the physical column id for physical attributes and
 * the user-defined-attribute id for UDAs.
 */
export interface AttributeRow {
  id: string;
  index: number;
  name: string;
  dataType: string;
  displayName: string;
  description: string;
  kind: "physical" | "user_defined";
  sourceTable: string;
  formula: string;
}

export function buildGlossaryIndex(entries: GlossaryEntry[]): Map<string, string> {
  const idx = new Map<string, string>();
  for (const entry of entries) {
    if (!entry.definition.trim()) continue;
    for (const { target_type, target_id } of entry.attachments) {
      if (target_type === "column" && target_id && !idx.has(target_id)) {
        idx.set(target_id, entry.definition);
      }
    }
  }
  return idx;
}

/** Flatten every model table's attributes into ordered rows. */
export function buildAttributeRows(args: {
  tables: ModelTable[];
  attributesByTable: Map<string, TableAttribute[]>;
  glossaryByColumnId: Map<string, string>;
}): AttributeRow[] {
  const { tables, attributesByTable, glossaryByColumnId } = args;
  const tablesById = new Map(tables.map((tb) => [tb.id, tb]));
  const rows: AttributeRow[] = [];
  let index = 0;

  for (const table of tables) {
    const attrs = attributesByTable.get(table.id) ?? [];
    for (const attr of attrs) {
      const owner = tablesById.get(attr.table_id) ?? table;
      index += 1;
      rows.push({
        id: attr.id,
        index,
        name: attr.name,
        dataType: attr.data_type,
        displayName: attr.display_name ?? attr.name,
        description: (attr.is_user_defined ? undefined : glossaryByColumnId.get(attr.id)) ?? attr.description ?? "",
        kind: attr.is_user_defined ? "user_defined" : "physical",
        sourceTable: owner.display_name,
        formula: attr.is_user_defined ? attr.expression ?? "" : "",
      });
    }
  }

  return rows;
}

// ---------------------------------------------------------------------------
// SELECT statement helpers
// ---------------------------------------------------------------------------

/**
 * The model's queryable column surface, as the set of names the query-router
 * binder can resolve in a SELECT: dimension names plus base-measure names.
 *
 * The binder resolves SELECT column references against dimension and measure
 * *names* only — never raw physical column names or UDA names — so building
 * the source SELECT from physical attributes would fail to bind and the router
 * would fall back to the logical query. Calculated and variant measures are
 * excluded because they have no single raw physical column (they expand to an
 * expression / window function and cannot appear in a flat detail SELECT).
 * Hidden dimensions/measures are excluded because the business view drops them.
 * Callers supply the existing owner's eligible fields; this helper only renders names.
 */
export function selectableColumnNames(args: {
  dimensions: Dimension[];
  measures: Measure[];
}): string[] {
  const { dimensions, measures } = args;
  const names: string[] = [];
  const seen = new Set<string>();
  const push = (n: string): void => {
    if (n && !seen.has(n)) {
      seen.add(n);
      names.push(n);
    }
  };

  for (const d of dimensions) {
    if (d.is_hidden) continue;
    push(d.name);
  }
  for (const m of measures) {
    if (m.is_hidden) continue;
    if (isCalculatedMeasure(m) || isTimeVariantMeasure(m)) continue;
    push(m.name);
  }
  return names;
}

/**
 * Build the logical model-level SELECT (`SELECT "a", "b" FROM "slug"`) over the
 * model's queryable columns. This is the statement sent to the query-router for
 * rewriting into the physical, joined, dialect-translated SELECT.
 */
export function buildModelSelectSql(slug: string, columnNames: string[]): string {
  if (!slug || columnNames.length === 0) return "";
  const cols = columnNames.map((n) => `"${n.replace(/"/g, '""')}"`).join(", ");
  return `SELECT ${cols} FROM "${slug.replace(/"/g, '""')}"`;
}

// ---------------------------------------------------------------------------
// Export serializers
// ---------------------------------------------------------------------------

export interface ExportLabels {
  headers: [string, string, string, string, string, string, string, string];
  kindPhysical: string;
  kindUda: string;
}

function rowValues(row: AttributeRow, labels: ExportLabels): string[] {
  return [
    String(row.index),
    row.name,
    row.dataType,
    row.displayName,
    row.description,
    row.kind === "user_defined" ? labels.kindUda : labels.kindPhysical,
    row.sourceTable,
    row.formula,
  ];
}

// Bug-7286: neutralise spreadsheet formula injection (leading =/+/-/@/tab/CR/LF)
// before RFC-4180 quoting. Attribute rows carry source-derived text (names,
// glossary descriptions, UDA formulas) that must never execute when the CSV is
// opened in a spreadsheet. The `index` column is a plain integer and is exempt.
function isPlainNumber(v: string): boolean {
  return /^-?\d+(?:\.\d+)?$/.test(v);
}

function csvCell(v: string): string {
  const guarded = isPlainNumber(v) ? v : csvSafeCell(v);
  if (/[",\n\r]/.test(guarded)) return `"${guarded.replace(/"/g, '""')}"`;
  return guarded;
}

export function rowsToCsv(rows: AttributeRow[], labels: ExportLabels): string {
  const lines = [labels.headers.map(csvCell).join(",")];
  for (const row of rows) {
    lines.push(rowValues(row, labels).map(csvCell).join(","));
  }
  return lines.join("\n");
}

export function rowsToJson(rows: AttributeRow[], labels: ExportLabels): string {
  const out = rows.map((row) => ({
    index: row.index,
    name: row.name,
    data_type: row.dataType,
    display_name: row.displayName,
    description: row.description,
    kind: row.kind === "user_defined" ? labels.kindUda : labels.kindPhysical,
    source_table: row.sourceTable,
    formula: row.formula,
  }));
  return JSON.stringify(out, null, 2);
}

export function rowsToText(rows: AttributeRow[], labels: ExportLabels): string {
  const matrix = [labels.headers, ...rows.map((row) => rowValues(row, labels))];
  const widths = labels.headers.map((_, c) =>
    Math.max(...matrix.map((r) => r[c].length)),
  );
  return matrix
    .map((r) => r.map((cell, c) => cell.padEnd(widths[c])).join("  ").trimEnd())
    .join("\n");
}

export async function rowsToXlsx(
  rows: AttributeRow[],
  labels: ExportLabels,
): Promise<Blob> {
  const wb = new ExcelJS.Workbook();
  const ws = wb.addWorksheet("Attributes");

  // Bug-7286: header labels are static i18n text (not source-derived), but guard
  // them too so the worksheet has no unguarded string-cell path — consistent with
  // the pivot XLSX export and safe against any future header source change.
  const header = ws.addRow(labels.headers.map((h) => csvSafeCell(h)));
  header.eachCell((cell) => {
    cell.fill = {
      type: "pattern",
      pattern: "solid",
      fgColor: { argb: "FF4472C4" },
    };
    cell.font = { bold: true, color: { argb: "FFFFFFFF" }, size: 11 };
  });

  for (const row of rows) {
    // Bug-7286: ExcelJS writes a string beginning with "=" as a live formula.
    // Guard every source-derived cell so planted formulas land as literal text.
    // The leading index column is a plain integer and stays numeric.
    ws.addRow(
      rowValues(row, labels).map((v) => (isPlainNumber(v) ? v : csvSafeCell(v))),
    );
  }

  for (let c = 1; c <= labels.headers.length; c++) {
    const col = ws.getColumn(c);
    let max = labels.headers[c - 1].length;
    col.eachCell?.((cell) => {
      const len = String(cell.value ?? "").length;
      if (len > max) max = len;
    });
    col.width = Math.min(60, Math.max(10, max + 2));
  }

  ws.views = [{ state: "frozen", ySplit: 1 }];

  const buffer = await wb.xlsx.writeBuffer();
  return new Blob([buffer], {
    type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  });
}
