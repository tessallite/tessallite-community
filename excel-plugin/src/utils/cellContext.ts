import { parseA1Cell, splitA1Address, splitA1Range } from './a1';

import { parseDrillMemberLabels, restoreDrillPopulation } from './drillMetadata';
import { decodePivotMemberCell } from './pivotMembers';
import { getTableMetadata, isMetadataFetchFailure } from './workbookMetadata';
import { fromExcelDateSerial, loadExcelDateAnchor, type ExcelDateType } from './excelDates';
import { TESSALLITE_CONNECTION_NAME } from './excelFormulas';

/** A single drill-through cell coordinate, in the backend's request shape
 * (DrillThroughFilter — drill_routes.py): {column, op, value}. */
export interface DrillFilter {
  column: string;
  op: string;
  value: unknown;
}

export interface CellContext {
  type: 'cube-formula' | 'plugin-table' | 'unknown';
  measureId?: string;
  measureName?: string;
  /** Cell coordinates — the row's dimension values — as backend grouping levels. */
  groupingLevels?: DrillFilter[];
  /** Slicer/member filters that constrain the selected value but are not row coordinates. */
  filters?: DrillFilter[];
  /** @deprecated Use groupingLevels for row coordinates and filters for slicers. */
  drillFilters?: DrillFilter[];
  projectId?: string;
  modelId?: string;
  personaId?: string;
  deployedVersionId?: string;
  factGroupId?: string;
  conversationId?: string;
  turnId?: string;
  unavailableReason?: string;
}

export interface MeasureLookup {
  byName: Map<string, string>;
  byDisplayName: Map<string, string>;
}

export function buildDrillRequestContext(
  ctx: CellContext,
  fallbackPersonaId?: string | null,
  paneVersion?: string | null,
  paneGroup?: string | null,
): Record<string, unknown> {
  const saved = ctx.type === 'plugin-table';
  const deployedVersionId = saved ? ctx.deployedVersionId : paneVersion;
  const factGroupId = saved ? ctx.factGroupId : paneGroup;
  return {
    ...(deployedVersionId ? { expected_deployed_version_id: deployedVersionId } : {}),
    ...(factGroupId ? { fact_group_id: factGroupId } : {}),
    grouping_levels: ctx.groupingLevels || [],
    filters: ctx.filters || [],
    ...(saved && ctx.filters && !ctx.personaId ? { expect_base_persona: true } : {}),
    persona_id: saved ? ctx.personaId : fallbackPersonaId || undefined,
  };
}

const CUBE_VALUE_RE = /^=CUBEVALUE\(/i;
const CUBE_MEMBER_RE = /^=CUBEMEMBER\(/i;
const MEASURE_EXPR_RE = /\[Measures\]\.\[([^\]]+)\]/i;
const UNSUPPORTED_CUBE_DRILL_CODE = 'cube_filter_context_unrecoverable';
/** The CUBE formula does not name the "Tessallite" connection as a literal. */
const CUBE_CONNECTION_NOT_TESSALLITE_CODE = 'cube_connection_not_tessallite';
const LITERAL_FIRST_ARG_RE = /^[^(]*\(\s*"((?:[^"]|"")*)"\s*[,)]/;
/** Bug-10306: the table's metadata could not be read just now (transient). */
export const METADATA_UNAVAILABLE_CODE = 'metadata_unavailable';
const DRILL_COORDINATE_UNAVAILABLE_CODE = 'drill_coordinate_unavailable';
/** The table carries an earlier-format record that cannot be proved to be its own. */
const LEGACY_RECORD_UNPROVEN_CODE = 'legacy_record_unproven';

export async function resolveCellContext(
  address: string,
  value: unknown,
  formula: string,
  measureLookup?: MeasureLookup,
): Promise<CellContext> {
  if (formula && (CUBE_VALUE_RE.test(formula) || CUBE_MEMBER_RE.test(formula))) {
    return resolveCubeFormulaContext(formula, measureLookup);
  }

  const metadata = await getTableMetadata(address, { bypassCache: true });
  // Bug-10306: a FAILED read is not an absence. Say "try again", not "this is
  // not a Tessallite table", through the Bug-10302 reason channel.
  if (metadata && isMetadataFetchFailure(metadata)) {
    return { type: 'unknown', unavailableReason: METADATA_UNAVAILABLE_CODE };
  }
  if (metadata?._legacyRecordUnproven) {
    return { type: 'unknown', unavailableReason: LEGACY_RECORD_UNPROVEN_CODE };
  }
  if (metadata && (metadata.projectId || metadata.conversationId)) {
    return resolvePluginTableContext(address, metadata);
  }

  return { type: 'unknown' };
}

/**
 * The workbook connection a CUBE formula evaluates through, when its first
 * argument is a string literal; null for a cell reference or any other
 * expression, whose connection the add-in cannot establish.
 */
function literalCubeConnection(formula: string): string | null {
  const match = formula.match(LITERAL_FIRST_ARG_RE);
  return match ? match[1].replace(/""/g, '"') : null;
}

function resolveCubeFormulaContext(formula: string, measureLookup?: MeasureLookup): CellContext {
  // The drill asks the pane's model for detail, which is the selected value's
  // detail only when the formula evaluates through the "Tessallite"
  // connection. Excel matches connection names regardless of case.
  const connection = literalCubeConnection(formula);
  if (connection === null || connection.toLowerCase() !== TESSALLITE_CONNECTION_NAME.toLowerCase()) {
    return { type: 'cube-formula', unavailableReason: CUBE_CONNECTION_NOT_TESSALLITE_CODE };
  }
  const args = parseCubeFunctionArgs(formula);
  const match = formula.match(MEASURE_EXPR_RE);
  if (match) {
    const measureName = unescapeMdxBracketContent(match[1]);
    let measureId: string | undefined;
    if (measureLookup) {
      measureId = measureLookup.byDisplayName.get(measureName) || measureLookup.byName.get(measureName);
    }
    const filterArgs = CUBE_VALUE_RE.test(formula) ? args.slice(2) : [];
    const drillFilters: DrillFilter[] = [];
    for (const arg of filterArgs) {
      if (!arg) continue;
      const parsed = parseCubeMemberFilter(arg);
      if (!parsed) {
        return {
          type: 'cube-formula',
          measureName,
          measureId,
          unavailableReason: UNSUPPORTED_CUBE_DRILL_CODE,
        };
      }
      drillFilters.push(parsed);
    }
    return {
      type: 'cube-formula',
      measureName,
      measureId,
      filters: drillFilters.length > 0 ? drillFilters : undefined,
      drillFilters: drillFilters.length > 0 ? drillFilters : undefined,
    };
  }
  return { type: 'cube-formula' };
}

function parseCubeFunctionArgs(formula: string): string[] {
  const open = formula.indexOf('(');
  const close = formula.lastIndexOf(')');
  if (open < 0 || close <= open) return [];
  const body = formula.slice(open + 1, close);
  const args: string[] = [];
  let current = '';
  let inString = false;
  for (let i = 0; i < body.length; i++) {
    const ch = body[i];
    if (ch === '"') {
      if (inString && body[i + 1] === '"') {
        current += '"';
        i += 1;
      } else {
        inString = !inString;
      }
      continue;
    }
    if (ch === ',' && !inString) {
      args.push(current.trim());
      current = '';
      continue;
    }
    current += ch;
  }
  if (current || body.endsWith(',')) args.push(current.trim());
  return args;
}

function parseCubeMemberFilter(arg: string): DrillFilter | null {
  const parts = parseMdxBracketSegments(arg);
  if (parts.length < 3) return null;
  const member = parts[parts.length - 1];
  const dimension = parts[parts.length - 2];
  if (!dimension || member === undefined || parts[0].toLowerCase() === 'measures') {
    return null;
  }
  return { column: dimension, op: 'eq', value: member };
}

function parseMdxBracketSegments(expr: string): string[] {
  const parts: string[] = [];
  for (let i = 0; i < expr.length; i++) {
    if (expr[i] !== '[') continue;
    let segment = '';
    i += 1;
    for (; i < expr.length; i++) {
      const ch = expr[i];
      if (ch === ']' && expr[i + 1] === ']') {
        segment += ']';
        i += 1;
        continue;
      }
      if (ch === ']') {
        parts.push(segment);
        break;
      }
      segment += ch;
    }
  }
  return parts;
}

function unescapeMdxBracketContent(value: string): string {
  return value.replace(/\]\]/g, ']');
}

function parseCellRef(cell: string): { col: number; row: number } {
  return parseA1Cell(cell) ?? { col: 0, row: 0 };
}

async function resolvePluginTableContext(
  cellAddress: string,
  metadata: Partial<import('./workbookMetadata').TableMetadata>,
): Promise<CellContext> {
  const population = restoreDrillPopulation(metadata.drillPopulation, metadata.personaId);
  const ctx: CellContext = {
    type: 'plugin-table',
    projectId: metadata.projectId,
    modelId: metadata.modelId,
    filters: population?.filters,
    personaId: metadata.personaId,
    deployedVersionId: metadata.deployedVersionId,
    factGroupId: metadata.factGroupId,
    conversationId: metadata.conversationId,
    turnId: metadata.turnId,
  };

  // The table's CURRENT top-left cell (getTableMetadata reads it live), so a
  // column inserted before the table does not shift the selected column.
  const tableStart = (metadata as Record<string, string>)?.['_tableStart'];
  if (!tableStart || !cellAddress) return ctx;

  // Parse the selected cell and table start to find column offset
  const address = splitA1Address(cellAddress);
  const cellRef = address.rangeRef;
  const selected = parseCellRef(cellRef);
  const start = parseCellRef(tableStart);
  const colOffset = selected.col - start.col;

  if (colOffset < 0) return ctx;

  // Resolve column header and measure
  let columnHeaders: string[] | null = null;
  const columnHeadersRaw = (metadata as Record<string, string>)?.['columnHeaders'];
  if (columnHeadersRaw) {
    try {
      const parsed: unknown = JSON.parse(columnHeadersRaw);
      if (Array.isArray(parsed)) columnHeaders = parsed as string[];
      const colHeader = columnHeaders?.[colOffset];
      if (colHeader) {
        ctx.measureName = colHeader;
      }
    } catch { /* ignore parse errors */ }
  }

  // measureColumns maps a column header to the measure's UUID (F-025-06 fix —
  // it previously stored the measure name, which 422'd as a UUID path param).
  // New inserts key the map by the worksheet headers actually written.
  const measureColumnsRaw = (metadata as Record<string, string>)?.['measureColumns'];
  if (measureColumnsRaw && ctx.measureName) {
    try {
      const measureColumns: Record<string, string> = JSON.parse(measureColumnsRaw);
      const measureId = measureColumns[ctx.measureName];
      if (measureId) {
        ctx.measureId = measureId;
      }
    } catch { /* ignore parse errors */ }
  }

  // Bug-10302: the table's producer may have recorded that per-cell drill is
  // not derivable for this shape (a cross-tab's composite headers). Report that
  // reason rather than the generic "no resolvable measure id", which reads like
  // a defect. A resolved measure wins: the marker only explains an absence.
  if (!ctx.measureId) {
    const reason = (metadata as Record<string, string>)?.['drillUnavailableReason'];
    if (reason) ctx.unavailableReason = reason;
    return ctx;
  }
  // The saved population is written last and retired before a refresh changes
  // values, so its absence never proves an ungrouped or unfiltered result.
  if (!population) {
    return { ...ctx, measureId: undefined, unavailableReason: 'drill_population_unavailable' };
  }
  if (!columnHeaders) return ctx;

  // The stored headers map a column position to a measure or dimension. They
  // hold only while the table's live header row still matches them: a column
  // inserted, removed or renamed inside the table moves every column after it.
  // A legacy worksheet blank has lost its identity. Refuse the whole drill if
  // any declared coordinate cannot be recovered.
  const unresolved: CellContext = {
    ...ctx, measureId: undefined, measureName: undefined, unavailableReason: DRILL_COORDINATE_UNAVAILABLE_CODE,
  };
  try {
    // The population's map is authoritative; a separately stored copy must agree.
    const dimensions = new Map<string, string>(Object.entries(population.dimensionColumns));
    const stored = metadata.dimensionColumns ? JSON.parse(metadata.dimensionColumns) : undefined;
    if (stored !== undefined && (!stored || typeof stored !== 'object' || Array.isArray(stored)
        || Object.keys(stored).length !== dimensions.size
        || Object.entries(stored).some(([header, key]) => dimensions.get(header) !== key))) return unresolved;
    if ([...dimensions.keys()].some(header => !columnHeaders.includes(header) || header === ctx.measureName)) {
      return unresolved;
    }
    const headers = columnHeaders;
    const dateTypes: (ExcelDateType | null)[] = metadata.dateTypes ? JSON.parse(metadata.dateTypes) : [];
    const labels = metadata.drillMemberLabels ? parseDrillMemberLabels(metadata.drillMemberLabels) : undefined;
    const cells = await readTableCells(cellAddress, start, headers.length, dimensions.size > 0, dateTypes.some(Boolean));
    if (cells === null) return { ...ctx, unavailableReason: METADATA_UNAVAILABLE_CODE };
    if (headers.some((header, index) => String(cells.headers[index] ?? '') !== header)) return unresolved;
    if (dimensions.size === 0) return ctx;
    const row = cells.row;
    if (!row) return { ...ctx, unavailableReason: DRILL_COORDINATE_UNAVAILABLE_CODE };

    const coordinates: DrillFilter[] = [];
    const resolvedDimensions = new Set<string>();
    for (const [index, header] of headers.entries()) {
      const column = dimensions.get(header);
      if (!column) continue;
      const cell = row[index];
      let value = labels ? decodePivotMemberCell(cell, labels) : cell;
      if (value === undefined || (!labels && (value === null || value === ''))) {
        return { ...ctx, unavailableReason: DRILL_COORDINATE_UNAVAILABLE_CODE };
      }
      const dateType = dateTypes[index];
      if (dateType && typeof value === 'number') {
        value = cells.dateAnchor === undefined ? undefined : fromExcelDateSerial(value, dateType, cells.dateAnchor);
        if (value === undefined) return { ...ctx, unavailableReason: METADATA_UNAVAILABLE_CODE };
      }
      resolvedDimensions.add(column);
      coordinates.push({ column, op: value === null ? 'is_null' : 'eq', value });
    }
    if ([...dimensions.values()].some(column => !resolvedDimensions.has(column))) {
      return { ...ctx, unavailableReason: DRILL_COORDINATE_UNAVAILABLE_CODE };
    }
    ctx.groupingLevels = coordinates;
    ctx.drillFilters = coordinates;
  } catch {
    return { ...ctx, unavailableReason: DRILL_COORDINATE_UNAVAILABLE_CODE };
  }

  return ctx;
}

/**
 * Read the table's live header row and, when `withRow`, the selected cell's
 * row, both from the table's first column, with the workbook's date anchor
 * when the row may contain native dates. `row` is absent when the selected
 * cell is in the header row. Null when the workbook could not be read.
 */
async function readTableCells(
  cellAddress: string,
  tableStart: { col: number; row: number },
  columnCount: number,
  withRow: boolean,
  hasDateColumns: boolean,
): Promise<{ headers: unknown[]; row?: unknown[]; dateAnchor?: number } | null> {
  if (typeof Excel === 'undefined' || columnCount <= 0) return null;
  const address = splitA1Address(cellAddress);
  const [selectedRowRef] = splitA1Range(address.rangeRef);
  const selected = parseCellRef(selectedRowRef);
  // Don't read the header row as a data row.
  const readRow = withRow && selected.row > tableStart.row;
  try {
    return await Excel.run(async (context) => {
      const sheet = address.qualified
        ? context.workbook.worksheets.getItem(address.sheetName)
        : context.workbook.worksheets.getActiveWorksheet();
      const headerRange = sheet.getRangeByIndexes(tableStart.row, tableStart.col, 1, columnCount);
      headerRange.load('values');
      const rowRange = readRow ? sheet.getRangeByIndexes(selected.row, tableStart.col, 1, columnCount) : null;
      rowRange?.load('values');
      const anchor = readRow && hasDateColumns ? loadExcelDateAnchor(context) : undefined;
      await context.sync();
      const headers = headerRange.values[0];
      if (!headers) return null;
      return { headers, row: rowRange?.values[0], dateAnchor: anchor?.value };
    });
  } catch {
    return null;
  }
}
