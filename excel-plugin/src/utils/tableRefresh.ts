/**
 * Task 2: Refresh tracked tables — re-execute Tessallite-inserted tables
 * on the active sheet using their stored semantic queries.
 *
 * Fail-closed: tables whose stored projectId/modelId do not match the active
 * session are SKIPPED (never silently re-pointed). Tables whose returned
 * column identities drift from the stored table are also skipped (schema changed).
 * Pivoted (cross-tab) tables are skipped because the pivot layout is not
 * reconstructible from the stored semanticQuery alone.
 * Agent-chat tables (source: 'agent') are skipped with an honest reason.
 */

import { ApiError, formatApiError } from '../api/client';
import {
  getTableMetadata,
  isMetadataFetchFailure,
  retireTableDrillPopulation,
  setTableMetadataWithinLock,
  unionTableRangeAddress,
  expandRangeRows,
  blockKeysForAddress,
  rangeRowColBounds,
  withTableLocksKeys,
  LockAcquireTimeoutError,
  type TableMetadata,
  invalidateMetadataCache,
} from './workbookMetadata';
import { writeWorksheetRows, type WorksheetWriteOptions } from './officeSpike';
import { toWorksheetValue, worksheetColumnTypes, worksheetDateTypes, type WorksheetValue } from './dataTypes';
import { getModelContext } from './storage';
import { ReportQueryError } from './zoneQuery';
import { executeQuery, type PluginExecuteParams } from '../api/queryRouter';
import type { WorkingScope, SemanticQuery, ExecuteResponse } from '../types/tessallite';
import { buildTableDrillMetadata, drillPopulation, worksheetDrillScope, dimensionIdentityToken, encodeDrillWorksheetRows, parseDrillMemberLabels, resultDrillColumns } from './drillMetadata';
import { strings, templates } from '../i18n/strings';
import {
  isProvenanceFooter,
  composeProvenanceFooter,
  footerSegmentValue,
  PROVENANCE_FOOTER_ROWS,
  FOOTER_FONT_ITALIC,
  FOOTER_FONT_SIZE,
  FOOTER_FONT_COLOR,
  PARTIAL_FOOTER_FONT_COLOR,
} from './provenanceFooter';
import { rowSecurityDeniedAll } from './rowSecurity';
import { tableResultStatus, zoneResultMeta } from './reportBuilderActions';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface RefreshableTable {
  name: string;
  rangeAddress: string;
  metadata: Partial<TableMetadata>;
}

export interface RefreshResult {
  refreshed: string[];
  skipped: { name: string; reason: string }[];
  // Bug-7397 R6: the table's DATA was refreshed successfully, but a non-fatal
  // issue occurred (e.g. the provenance write-back failed). Reported honestly
  // rather than swallowed, so the UI can warn and the user knows a later
  // refresh may not work.
  warnings: { name: string; reason: string }[];
}

/**
 * Bug-7397 R12-5: one flattened row per table the user needs to know about,
 * ready for the details surface. Pure and exported so the mapping from
 * skipped/warnings to a displayable list is testable without rendering, and so
 * the producer (refreshTables) and the consumer (RefreshDetailsPanel) share one
 * shape instead of the UI re-deriving it.
 */
export interface RefreshDetailRow {
  name: string;
  reason: string;
  kind: 'skipped' | 'warning';
}

/**
 * Outcome of one in-place table rewrite. `out-of-bounds`,
 * `growth-zone-occupied` and `sheet-protected` all mean NOTHING was mutated --
 * they are separated because the user's remedy differs (refresh again, clear
 * the cells below, or unprotect the sheet).
 */
type RewriteOutcome =
  | { kind: 'written'; footerWritten: boolean }
  | { kind: 'out-of-bounds' }
  | { kind: 'growth-zone-occupied' }
  | { kind: 'sheet-protected' };

/**
 * DR-01 (Bug-10260): the footer a refresh writes describes THAT refresh. The
 * text is built from the existing footer only for labels that are not stored
 * in metadata (model and unchanged persona); completeness, persona and time
 * come from the execution just performed.
 */
interface RefreshFooterPlan {
  text: (existingFooter: string) => string;
  partial: boolean;
}

/** The persona a refresh executes under, with its display label when known. */
export interface RefreshPersona {
  id?: string | null;
  label?: string | null;
}

/**
 * Bug-7397 R12 review round 4, finding 2: an `Excel.run` batch is NOT
 * transactional. If `context.sync()` rejects after the resize/values/clear
 * operations were already applied, the sheet HAS changed. Reporting that as an
 * ordinary skip ("was not changed at all, refresh again") is a false statement
 * about the user's data and invites a retry against a half-rewritten table.
 * `rewriteTableBody` therefore reports whether it had queued any mutation when
 * it failed, and the caller downgrades to a warning naming the table.
 */
export class PartialRewriteError extends Error {
  constructor(readonly cause: unknown) {
    super('The table rewrite failed after some changes had already been applied');
    this.name = 'PartialRewriteError';
  }
}

export function buildRefreshDetailRows(result: RefreshResult): RefreshDetailRow[] {
  return [
    ...result.skipped.map(s => ({ name: s.name, reason: s.reason, kind: 'skipped' as const })),
    ...result.warnings.map(w => ({ name: w.name, reason: w.reason, kind: 'warning' as const })),
  ];
}

// ---------------------------------------------------------------------------
// Pure logic: list refreshable tables (testable without Excel)
// ---------------------------------------------------------------------------

/**
 * From a list of table entries (name + range + metadata), filter to those that
 * have enough provenance to be refreshable: semanticQuery + projectId + modelId.
 */
export function filterRefreshableTables(
  tables: { name: string; rangeAddress: string; metadata: Partial<TableMetadata> }[],
): RefreshableTable[] {
  return tables.filter(
    t => t.metadata.semanticQuery && t.metadata.projectId && t.metadata.modelId,
  ) as RefreshableTable[];
}

/**
 * Validate a single table's metadata against the active model context.
 * Returns null if valid, or a skip reason string if mismatched.
 */
export function validateTableContext(
  metadata: Partial<TableMetadata>,
  activeProjectId: string,
  activeModelId: string,
): string | null {
  if (metadata.projectId !== activeProjectId) {
    return strings.tableRefresh.projectMismatchSkip;
  }
  if (metadata.modelId !== activeModelId) {
    return strings.tableRefresh.modelMismatchSkip;
  }
  return null;
}

/**
 * Parse stored column headers from their persisted JSON string format.
 * The producer (useExcel.ts) stores headers as JSON.stringify(string[]).
 * Returns null if parsing fails (corrupted metadata).
 */
export function parseStoredColumnHeaders(raw: string): string[] | null {
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed) && parsed.every(h => typeof h === 'string')) {
      return parsed;
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * Compare columns in workbook order, using headers in drift messages.
 * Returns null if they match, or a reason string on drift.
 */
export function validateColumnHeaders(
  returnedHeaders: string[],
  storedHeaders: string[],
  matches = (index: number) => storedHeaders[index] === returnedHeaders[index],
): string | null {
  if (storedHeaders.length !== returnedHeaders.length) {
    return templates.tableRefresh.columnCountChanged();
  }
  for (let i = 0; i < storedHeaders.length; i++) {
    if (!matches(i)) {
      return templates.tableRefresh.columnRenamed(storedHeaders[i], returnedHeaders[i]);
    }
  }
  return null;
}

/**
 * F3: Detect agent-chat provenance objects that are not executable queries.
 * Agent inserts store { source: 'agent', conversation_id, message_id }.
 */
export function isAgentSourcedQuery(parsed: unknown): boolean {
  if (typeof parsed !== 'object' || parsed === null) return false;
  const obj = parsed as Record<string, unknown>;
  return obj.source === 'agent' || !Array.isArray(obj.measures);
}

function parseColumnMap(raw?: string): Map<string, string> {
  try {
    const parsed: unknown = raw && JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return new Map(Object.entries(parsed).filter(
        (entry): entry is [string, string] => typeof entry[1] === 'string',
      ));
    }
  } catch {
    // Older tables and unreadable drill metadata can still use saved headers.
  }
  return new Map();
}

function validateResultColumns(
  keys: string[],
  annotation: ExecuteResponse['annotation'],
  storedHeaders: string[],
  query: SemanticQuery,
  metadata: Partial<TableMetadata>,
): string | null {
  const measures = parseColumnMap(metadata.measureColumns);
  const dimensions = parseColumnMap(metadata.dimensionColumns);
  const identities = parseColumnMap(metadata.dimensionIdentities);
  const fields = keys.map(key => ({
    measure: annotation?.measures?.[key],
    dimension: annotation?.dimensions?.[key] ?? annotation?.timeDimensions?.[key],
  }));
  const titles = keys.map((key, i) => fields[i].dimension?.title ?? fields[i].measure?.title ?? key);
  const pivoted = metadata.drillUnavailableReason === 'pivoted_cross_tab';

  if (!metadata.dimensionIdentities && fields.some(({ dimension }) => dimension?.identity)) {
    return pivoted ? strings.tableRefresh.pivotedSkip : strings.tableRefresh.missingDimensionIdentitySkip;
  }

  const drift = validateColumnHeaders(titles, storedHeaders, i => {
    const header = storedHeaders[i];
    const { measure, dimension } = fields[i];
    const storedMeasure = measures.get(header);
    const mappedDimension = dimensions.get(header);
    if (storedMeasure && mappedDimension) return false;
    if (storedMeasure && (measure?.id || dimension)) return measure?.id === storedMeasure;

    const storedDimension = mappedDimension ??
      (query.dimensions?.includes(header) ? header : undefined);
    const storedIdentity = storedDimension && identities.get(storedDimension);
    if (storedIdentity || dimension?.identity) {
      return !measure && keys[i] === storedDimension && dimension?.identity !== undefined &&
        storedIdentity === dimensionIdentityToken(dimension.identity);
    }
    if (storedDimension && (measure || keys[i] !== storedDimension)) return false;

    if (measure && query.measures && !query.measures.includes(keys[i])) return false;
    return header === titles[i] || (storedDimension !== undefined && header === storedDimension);
  });
  return drift && (pivoted || (!metadata.measureColumns && !metadata.dimensionColumns))
    ? strings.tableRefresh.pivotedSkip : drift;
}

// ---------------------------------------------------------------------------
// Excel-dependent: enumerate tables on active sheet
// ---------------------------------------------------------------------------

/**
 * Enumerate Excel tables on the active sheet (or workbook) and read their
 * Tessallite metadata. Returns raw entries for filterRefreshableTables.
 */
export async function listTrackedTables(
  scope: 'activeSheet' | 'workbook',
): Promise<{ name: string; rangeAddress: string; metadata: Partial<TableMetadata> }[]> {
  const results: { name: string; rangeAddress: string; metadata: Partial<TableMetadata> }[] = [];

  if (typeof Excel === 'undefined') return results;

  await Excel.run(async (context) => {
    const tables = scope === 'activeSheet'
      ? context.workbook.worksheets.getActiveWorksheet().tables
      : context.workbook.tables;
    tables.load('items/name');
    await context.sync();

    // Load ranges for all tables
    const ranges = tables.items.map(t => {
      const range = t.getRange();
      range.load('address');
      return range;
    });
    await context.sync();

    for (let i = 0; i < tables.items.length; i++) {
      const address = ranges[i].address;
      const metadata = await getTableMetadata(address);
      results.push({ name: tables.items[i].name, rangeAddress: address, metadata });
    }
  });

  return results;
}

/**
 * Bug-7397 R6: enumerate table identities (name + range address) ONLY, without
 * reading provenance. The authoritative metadata read must happen INSIDE the
 * per-table lock (see refreshTables), so this cheap pass just tells the loop
 * which tables exist and where. Reading metadata here (as listTrackedTables
 * does) would take a snapshot OUTSIDE the lock that a concurrent insert could
 * supersede before we ever acquire it -- the exact stale-read gap the lock
 * closes.
 */
export async function listTrackedTableRanges(
  scope: 'activeSheet' | 'workbook',
): Promise<{ name: string; rangeAddress: string }[]> {
  const results: { name: string; rangeAddress: string }[] = [];

  if (typeof Excel === 'undefined') return results;

  await Excel.run(async (context) => {
    const tables = scope === 'activeSheet'
      ? context.workbook.worksheets.getActiveWorksheet().tables
      : context.workbook.tables;
    tables.load('items/name');
    await context.sync();

    const ranges = tables.items.map(t => {
      const range = t.getRange();
      range.load('address');
      return range;
    });
    await context.sync();

    for (let i = 0; i < tables.items.length; i++) {
      results.push({ name: tables.items[i].name, rangeAddress: ranges[i].address });
    }
  });

  return results;
}

// ---------------------------------------------------------------------------
// Core refresh logic
// ---------------------------------------------------------------------------

/**
 * Bug-7397 R9: refresh ONE table under SPATIAL BLOCK LOCKS.
 *
 * A refresh only learns its intended (post-growth) extent AFTER executeQuery
 * returns, so the sequence is: read metadata + execute the query UNLOCKED
 * (nothing is written yet) -> compute the union of the current and intended
 * extent -> acquire the block locks covering that union -> RE-READ and
 * re-validate metadata under the lock -> rewrite -> write back. The blocks are
 * the exclusion mechanism (any insert/refresh touching these cells shares a
 * block key by construction); the under-lock re-read is only a consistency
 * check that the provenance we executed against was not superseded by a
 * concurrent insert during the unlocked phase -- if it was, we skip (the
 * concurrent write stands), we never write a stale query's result over it.
 */
async function refreshTable(
  table: { name: string; rangeAddress: string },
  activeCtx: { projectId: string; modelId: string },
  persona: RefreshPersona,
  result: RefreshResult,
  lockTimeoutMs?: number,
  workingScope?: WorkingScope,
  isCurrent?: () => boolean,
  currency?: string,
): Promise<void> {
  const requestedPersonaId = persona.id || undefined;
  // ---- Phase A (unlocked): read provenance, validate, execute the query. ----
  const metadata = await getTableMetadata(table.rangeAddress);

  // Bug-8424: a metadata READ FAILURE is not an absent-provenance table. It
  // used to land in the silent branch below and drop the table with no reason,
  // so a transient host error made Refresh report fewer tables than the user
  // has, with no visible cause. Report it like every other degrade path here.
  if (isMetadataFetchFailure(metadata)) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.metadataFetchFailedSkip });
    return;
  }

  if (metadata._legacyRecordUnproven) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.legacyRecordUnprovenSkip });
    return;
  }

  // Not (or no longer) refreshable. A plain non-Tessallite table is silently
  // ignored; a table that LOST its provenance is reported honestly.
  if (!metadata.projectId && !metadata.modelId && !metadata.semanticQuery) {
    return; // never was a tracked Tessallite table
  }
  if (metadata.drillUnavailableReason === 'drill_extract') {
    result.skipped.push({ name: table.name, reason: strings.drill.snapshot });
    return;
  }
  if (!metadata.semanticQuery || !metadata.projectId || !metadata.modelId) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.metadataModifiedSkip });
    return;
  }

  // Fail-closed: model/project mismatch -> skip.
  const mismatch = validateTableContext(metadata, activeCtx.projectId, activeCtx.modelId);
  if (mismatch) {
    result.skipped.push({ name: table.name, reason: mismatch });
    return;
  }

  // Parse the stored semantic query.
  let parsed: unknown;
  try {
    parsed = JSON.parse(metadata.semanticQuery);
  } catch {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.corruptedQuerySkip });
    return;
  }

  // F3: Detect agent-chat provenance objects (not executable queries).
  if (isAgentSourcedQuery(parsed)) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.agentSourceSkip });
    return;
  }

  const query = parsed as SemanticQuery;

  // Execute via the governed plugin-execute endpoint.
  const params: PluginExecuteParams = {
    projectId: activeCtx.projectId,
    modelId: activeCtx.modelId,
    personaId: requestedPersonaId,
    ...workingScope,
  };

  let executeResult: ExecuteResponse;
  try {
    executeResult = await executeQuery(query, params);
  } catch (error) {
    const listConflict = error instanceof ApiError && error.status === 409 && query.filters?.some(f => f.namedSet);
    const reason = error instanceof ReportQueryError ? error.message
      : listConflict ? strings.provenance.listUnavailable
      : error instanceof ApiError ? formatApiError(error, true)
      : strings.tableRefresh.executionFailedSkip;
    result.skipped.push({ name: table.name, reason });
    return;
  }

  if (isCurrent && !isCurrent()) {
    result.skipped.push({name: table.name, reason: strings.persona.unavailable});
    return;
  }

  // DR-01 (Bug-10260): a deny-all is a permission outcome, not a measurement.
  // It must be checked on the sentinel, before the row count: a COUNT-shaped
  // measure over the rewritten `WHERE 0 = 1` still returns one row of 0.
  if (rowSecurityDeniedAll(executeResult)) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.rowSecurityDeniedSkip });
    return;
  }

  if (!executeResult.data || executeResult.data.length === 0) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.noResultsSkip });
    return;
  }

  if (!metadata.columnHeaders) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.noStoredHeadersSkip });
    return;
  }
  const storedHeaders = parseStoredColumnHeaders(metadata.columnHeaders);
  if (!storedHeaders) {
    result.skipped.push({ name: table.name, reason: strings.tableRefresh.corruptedHeadersSkip });
    return;
  }
  const technicalKeys = Object.keys(executeResult.data[0]);
  const drift = validateResultColumns(technicalKeys, executeResult.annotation, storedHeaders, query, metadata);
  if (drift) {
    result.skipped.push({ name: table.name, reason: drift });
    return;
  }

  // Write the validated columns in place using the workbook's existing headers.
  const formatTokens = technicalKeys.map(key => executeResult.annotation?.measures?.[key]?.format);
  const numberFormats = technicalKeys.map(key => executeResult.annotation?.measures?.[key]?.worksheet_format);
  const columnTypes = worksheetColumnTypes(technicalKeys, executeResult.annotation);
  const dateTypes = worksheetDateTypes(columnTypes);
  let rows: WorksheetValue[][] = executeResult.data.map(row =>
    technicalKeys.map(key => toWorksheetValue(row[key])),
  );

  const columns = resultDrillColumns(technicalKeys, executeResult.annotation, executeResult.result_meta?.column_roles);
  const { dimensionColumns } = buildTableDrillMetadata(executeResult.annotation, columns, storedHeaders);
  const grouped = Object.keys(dimensionColumns).length > 0;
  if (metadata.drillMemberLabels) {
    try {
      const labels = parseDrillMemberLabels(metadata.drillMemberLabels);
      if (!grouped) {
        throw new Error('Unverified worksheet drill dimensions');
      }
      rows = encodeDrillWorksheetRows(rows, { columns, rows: executeResult.data }, labels);
    } catch {
      result.skipped.push({ name: table.name, reason: strings.toasts.drillCoordinateUnavailable });
      return;
    }
  }

  // DR-01 (Bug-10260): completeness, result identity and persona of THIS
  // execution. They replace the stored values; keeping the old ones would
  // label new data with an earlier result's status or another persona.
  const status = tableResultStatus(zoneResultMeta(executeResult), rows.length, { showRequestedLimit: true });
  const partial = status.resultCompleteness === 'partial';
  const { drillExecution, ...drillScope } = worksheetDrillScope(executeResult.query ?? { persona_id: requestedPersonaId });
  const { personaId } = drillScope;
  // Like insertion: every column of THIS execution has a known role, so its
  // dimension map (explicitly empty when ungrouped) is complete.
  const population = metadata.measureColumns && (grouped || columns.every(column => column.role === 'measure'))
    ? drillPopulation(drillExecution, dimensionColumns) : undefined;
  const personaLabel = requestedPersonaId === personaId ? persona.label : undefined;
  const personaChanged = (metadata.personaId || undefined) !== personaId;
  const footerPlan = (timestamp: string): RefreshFooterPlan => ({
    partial,
    text: (existingFooter) => composeProvenanceFooter({
      model: footerSegmentValue(existingFooter, strings.provenance.model) ?? metadata.modelId,
      persona: !personaId
        ? null
        : personaChanged
          ? (personaLabel || personaId)
          : (footerSegmentValue(existingFooter, strings.provenance.viewingAs) ?? personaLabel ?? personaId),
      semanticQuery: metadata.semanticQuery,
      resultStatus: status.resultStatus,
      partial,
      isoTimestamp: timestamp,
    }),
  });

  // ---- Phase B: acquire the block locks covering the UNION of the current
  // and intended (post-growth) extent, then re-validate + rewrite + write back. ----
  // Bug-7397 R11-1 (a): re-fetch the LIVE range immediately before computing the
  // union so the declaration starts fresh -- the enumeration snapshot may be
  // stale (a user can auto-expand a table by typing below it, and table N is
  // reached after N-1 tables' worth of round trips). (b) below makes it hold BY
  // CONSTRUCTION even if the live table grows again after this read.
  const liveAddress = (await getActualTableRange(table.name)) || table.rangeAddress;
  const unionAddr = unionTableRangeAddress(liveAddress, rows.length + 1, storedHeaders.length);
  // Bug-7397 R12-2: the PROVENANCE FOOTER is part of this operation's footprint,
  // not an afterthought. It sits one row below the body, so a refresh that grows
  // the table writes result data over the footer's current cell, and a refresh
  // that shrinks it strands the footer below cleared rows. Extending the union
  // by PROVENANCE_FOOTER_ROWS brings BOTH the footer's current position and its
  // post-resize position inside the locked rectangle, the under-lock bounds
  // check, and the single rewrite batch -- so the footer moves atomically with
  // the body instead of being eaten or orphaned.
  const lockedAddr = expandRangeRows(unionAddr, PROVENANCE_FOOTER_ROWS);
  const blockKeys = blockKeysForAddress(lockedAddr);
  const declaredBounds = rangeRowColBounds(lockedAddr);

  try {
    await withTableLocksKeys(blockKeys, async () => {
      if (isCurrent && !isCurrent()) {
        result.skipped.push({name: table.name, reason: strings.persona.unavailable});
        return;
      }
      // Re-read provenance under the lock. The held blocks cover every cell we
      // will touch, so this is a consistency check (not the exclusion): if a
      // PROVENANCE writer intervened during the unlocked Phase A, the result we
      // computed is for a stale snapshot -> skip; the newer write stands and is
      // never overwritten. Bug-7397 R10-2: compare the TIMESTAMP (every metadata
      // write stamps a fresh one) so a concurrent re-insert of the SAME query
      // with new data is also caught -- and columnHeaders, since Phase A's drift
      // check authorised a POSITIONAL write against the old header order.
      //
      // Bug-7397 R12-4: this MUST bypass the TTL cache. `getTableMetadata` keeps
      // results for METADATA_CACHE_TTL_MS, and Phase A's own read populated that
      // cache for this very address -- so a cached re-read would compare the
      // original snapshot against ITSELF, doing zero host I/O and structurally
      // unable to report a change. It happened to behave correctly only because
      // provenance writes invalidate the entry for their own rangeKey; that
      // coupling is incidental, not a property of this check. Forcing a host
      // read makes the check correct by its own logic, and stops depending on an
      // invalidation that lives in another module.
      //
      // SCOPE, stated honestly: this compares PROVENANCE. It cannot see a writer
      // that changed cells without changing provenance (a formula/literal/KPI
      // write). Those are excluded by the BLOCK LOCKS -- since R12-1 every
      // first-party cell writer acquires the blocks covering the cells it
      // writes, so such a writer cannot be running concurrently here at all.
      const current = await getTableMetadata(table.rangeAddress, { bypassCache: true });
      if (isCurrent && !isCurrent()) {
        result.skipped.push({name: table.name, reason: strings.persona.unavailable});
        return;
      }
      // Bug-8424: a FAILED re-read has every field undefined, so the comparison
      // below would call it a concurrent modification — a confident, wrong
      // reason for a read that simply did not happen. Say what actually
      // occurred; we still refuse to write, which is the safe outcome either way.
      if (isMetadataFetchFailure(current)) {
        result.skipped.push({ name: table.name, reason: strings.tableRefresh.metadataFetchFailedSkip });
        return;
      }
      if (current.semanticQuery !== metadata.semanticQuery ||
          current.projectId !== metadata.projectId ||
          current.modelId !== metadata.modelId ||
          current.deployedVersionId !== metadata.deployedVersionId ||
          current.drillPopulation !== metadata.drillPopulation ||
          current.personaId !== metadata.personaId ||
          current.factGroupId !== metadata.factGroupId ||
          current.timestamp !== metadata.timestamp ||
          current.columnHeaders !== metadata.columnHeaders ||
          current.measureColumns !== metadata.measureColumns ||
          current.dimensionColumns !== metadata.dimensionColumns ||
          current.drillMemberLabels !== metadata.drillMemberLabels ||
          current.dimensionIdentities !== metadata.dimensionIdentities) {
        result.skipped.push({ name: table.name, reason: strings.tableRefresh.concurrentModificationSkip });
        return;
      }

      // One timestamp for BOTH the rewritten footer and the persisted
      // provenance, so the date a reader sees in the sheet is the date stored
      // with the table (two `new Date()` calls could straddle a minute
      // boundary and disagree).
      const refreshTimestamp = new Date().toISOString();

      try {
        // Bug-7397 R11-1 (b): rewriteTableBody validates, UNDER THE LOCK, that the
        // live table still fits the declared/locked rectangle before mutating. If
        // the table grew past it since the union was computed, it returns false
        // and writes NOTHING -> skip honestly (never clear/erase unlocked cells).
        const outcome = await rewriteTableBody(
          table.name, rows, declaredBounds, footerPlan(refreshTimestamp), { formatTokens, numberFormats, columnTypes, currency }, current.drillPopulation,
        );
        if (outcome.kind === 'out-of-bounds') {
          // Distinct from a provenance change: the table itself grew/moved past
          // the locked rectangle, so we skipped rather than touch unlocked cells.
          result.skipped.push({ name: table.name, reason: strings.tableRefresh.tableResizedSkip });
          return;
        }
        if (outcome.kind === 'sheet-protected') {
          result.skipped.push({ name: table.name, reason: strings.tableRefresh.sheetProtectedSkip });
          return;
        }
        if (outcome.kind === 'growth-zone-occupied') {
          // Bug-8340: the query now returns more rows than the table holds, and
          // the rows it would grow into are not empty. Refuse rather than
          // destroy the user's own content -- the details surface names the
          // table and tells them what to clear.
          result.skipped.push({ name: table.name, reason: strings.tableRefresh.growthZoneOccupiedSkip });
          return;
        }
        // Bug-7397 fix #3: read the table's ACTUAL post-resize range so
        // the provenance range reflects the current extent.
        const actualRange = await getActualTableRange(table.name);
        const writeBackAddress = actualRange || table.rangeAddress;

        // F5a: write back the updated provenance. setTableMetadataWithinLock
        // (NOT the self-locking setTableMetadata) because we already hold the blocks.
        const wroteBack = await updateTableProvenance(writeBackAddress, current, {
          timestamp: refreshTimestamp,
          ...drillScope,
          drillPopulation: population,
          dimensionColumns: population ? (grouped ? JSON.stringify(dimensionColumns) : undefined) : current.dimensionColumns,
          resultId: status.resultId,
          resultCompleteness: status.resultCompleteness,
          dateTypes: (grouped || current.dimensionColumns) && dateTypes.some(Boolean) ? JSON.stringify(dateTypes) : undefined,
        });
        result.refreshed.push(table.name);
        if (!wroteBack) {
          result.warnings.push({ name: table.name, reason: strings.tableRefresh.provenanceWriteBackFailed });
        }
        if (partial) {
          result.warnings.push({
            name: table.name,
            reason: outcome.footerWritten
              ? strings.tableRefresh.partialResultWarning
              : strings.tableRefresh.partialResultNoFooterWarning,
          });
        }
      } catch (err) {
        if (err instanceof PartialRewriteError) {
          // Bug-7397 R12-R4-2: the sheet HAS changed -- calling this a skip
          // ("was not changed at all") would be a false statement about the
          // user's data, and would invite a retry against a half-rewritten
          // table. Surface it as a warning naming the table instead.
          result.warnings.push({ name: table.name, reason: strings.tableRefresh.partialRewriteWarning });
          return;
        }
        result.skipped.push({ name: table.name, reason: strings.tableRefresh.writeFailedSkip });
      }
    }, lockTimeoutMs === undefined ? undefined : { timeoutMs: lockTimeoutMs });
  } catch (err) {
    // Bug-7397 R12-3: the blocks covering this table were held past the
    // acquisition deadline (a wedged Office host call in another operation's
    // critical section). Nothing was read, executed against, or written here --
    // report it as an honest skip with a retry hint rather than hanging the
    // whole refresh silently.
    if (err instanceof LockAcquireTimeoutError) {
      result.skipped.push({ name: table.name, reason: strings.tableRefresh.lockBusySkip });
      return;
    }
    throw err;
  }
}

/**
 * Refresh all Tessallite-tracked tables in the given scope.
 * Re-executes each stored semantic query through the governed plugin-execute
 * endpoint under the CURRENT persona, and records that persona on the table.
 */
export async function refreshTables(
  scope: 'activeSheet' | 'workbook',
  personaId?: string | null,
  options?: {
    // Bug-7397 R12-3: how long each table waits for the cell blocks it needs
    // before skipping honestly. Omitted in production (the module default
    // applies); an explicit value lets a caller shorten the wait.
    lockTimeoutMs?: number;
    workingScope?: WorkingScope;
    isCurrent?: () => boolean;
    // DR-01: display label of `personaId`, written to the footer when the
    // refresh runs under a different persona than the table was built with.
    personaLabel?: string | null;
    currency?: string;
    // The model the calling pane shows for its own workbook. The stored
    // functions context belongs to whichever workbook claimed it last, so a
    // pane passes its own selection; null means it has no model selected.
    model?: { projectId: string; modelId: string } | null;
  },
): Promise<RefreshResult> {
  const result: RefreshResult = { refreshed: [], skipped: [], warnings: [] };

  const activeCtx = options?.model !== undefined ? options.model : await getModelContext();
  if (!activeCtx) {
    // F5b: surface an honest reason when no model is selected instead of
    // returning a silent empty result that the UI reports as "0 refreshed".
    // This branch only reports; it never executes or writes, so reading
    // metadata outside a lock here is safe (the value is not acted on).
    const rawTables = await listTrackedTables(scope);
    const refreshable = filterRefreshableTables(rawTables);
    for (const table of refreshable) {
      result.skipped.push({ name: table.name, reason: strings.tableRefresh.noModelSelected });
    }
    return result;
  }

  // Bug-7397 R9: enumerate table identities only. refreshTable acquires the
  // spatial block locks itself (it can only compute the locked extent after
  // executing the query), so no lock is held here.
  const tables = await listTrackedTableRanges(scope);
  if (tables.length === 0) return result;

  for (const table of tables) {
    // Bug-7397 R10-1: rewriteTableBody no longer shifts cells, so an earlier
    // table's refresh cannot move a later one -- the enumerated address stays
    // valid and no by-name re-resolution workaround is needed.
    await refreshTable(
      table, activeCtx, { id: personaId, label: options?.personaLabel }, result,
      options?.lockTimeoutMs, options?.workingScope, options?.isCurrent, options?.currency,
    );
  }

  // Invalidate metadata cache so subsequent reads pick up updated timestamps.
  invalidateMetadataCache();

  // Refresh PivotTables that may reference the updated backing tables. DR-05
  // (Bug-10264): a failure is a warning next to the successful table refresh,
  // never silent and never a rollback of data already written.
  if (result.refreshed.length > 0) {
    result.warnings.push(...await refreshPivotTables(new Set(result.refreshed)));
  }

  return result;
}

// ---------------------------------------------------------------------------
// Excel write helpers
// ---------------------------------------------------------------------------

/**
 * Bug-7397 fix #3: read a table's current range address AFTER a resize
 * (rewriteTableBody can change the row count), so the persisted
 * provenance range reflects the actual post-refresh extent.
 */
async function getActualTableRange(tableName: string): Promise<string | null> {
  if (typeof Excel === 'undefined') return null;
  let address: string | null = null;
  try {
    await Excel.run(async (context) => {
      const table = context.workbook.tables.getItem(tableName);
      const range = table.getRange();
      range.load('address');
      await context.sync();
      address = range.address;
    });
  } catch {
    return null;
  }
  return address;
}

/**
 * Rewrite a table's body IN PLACE. Returns true on success, false if the LIVE
 * table extends past `declared` (the locked union rectangle) -- in which case
 * NOTHING is mutated (the caller skips the table). Bug-7397 R11-1: the declared
 * extent is computed before acquiring the lock; if the live table auto-expanded
 * (e.g. a user typed below it) since then, resizing/clearing to the query result
 * would reach cells OUTSIDE the held blocks AND could erase user data. The
 * under-lock bounds check makes the footprint invariant hold BY CONSTRUCTION
 * (its only failure mode is a safe skip, never "write anyway").
 */
async function rewriteTableBody(
  tableName: string,
  rows: WorksheetValue[][],
  declared: { startRow: number; startCol: number; endRow: number; endCol: number },
  footer: RefreshFooterPlan,
  formats: WorksheetWriteOptions,
  previousPopulation?: string,
): Promise<RewriteOutcome> {
  if (typeof Excel === 'undefined') return { kind: 'written', footerWritten: false };

  let withinBounds = true;
  let occupiedGrowthZone = false;
  let sheetProtected = false;
  let footerWritten = false;
  // Bug-7397 R12-R4-2: set the instant the first mutating operation is QUEUED.
  // If the batch's sync then fails, the sheet may already be changed.
  let mutationsQueued = false;
  try {
    await Excel.run(async (context) => {
    const table = context.workbook.tables.getItem(tableName);
    if (previousPopulation) table.load('id');
    const headerRange = table.getHeaderRowRange();
    headerRange.load('rowIndex, columnIndex, columnCount');
    const bodyRange = table.getDataBodyRange();
    bodyRange.load('rowCount');
    const lastBodyRow = bodyRange.getLastRow();
    lastBodyRow.load('values');
    const sheet = table.getRange().worksheet;
    // Bug-13215: Excel rejects every write on a protected sheet, so the batch
    // would fail with nothing applied and be reported as a possible half
    // rewrite. Check first and skip with the real reason.
    sheet.protection.load('protected');
    await context.sync();
    if (sheet.protection.protected) {
      sheetProtected = true;
      return; // NO mutation
    }

    const colCount = headerRange.columnCount;
    const startRow = headerRange.rowIndex;
    const startCol = headerRange.columnIndex;
    // An interrupted refresh can leave our source line as the table's last row
    // (Excel expands a table over a value written directly below it). It is
    // still the source line, not data.
    const [lastFirstCell, ...lastOtherCells] = lastBodyRow.values[0];
    const footerInTable = isProvenanceFooter(lastFirstCell) && lastOtherCells.every(cell => cell === '');
    const oldBodyRows = bodyRange.rowCount - (footerInTable ? 1 : 0);
    const newBodyRows = rows.length;

    // Bug-7397 R12-2: the provenance footer's rows, before and after the resize.
    const oldFooterRow = startRow + 1 + oldBodyRows;
    const newFooterRow = startRow + 1 + newBodyRows;

    // Bug-7397 R11-1 (b): verify the mutation stays within the DECLARED (locked)
    // rectangle BEFORE touching anything. The touched extent spans the header,
    // max(old, new) body rows (a shrink still clears the old rows) AND the
    // footer row at whichever of its two positions is lower -- which is exactly
    // max(oldFooterRow, newFooterRow). If the live table grew past what was
    // declared/locked, abort without mutating.
    const usedEndRow = Math.max(oldFooterRow, newFooterRow);
    const usedEndCol = startCol + colCount - 1;
    if (startRow < declared.startRow || startCol < declared.startCol ||
        usedEndRow > declared.endRow || usedEndCol > declared.endCol) {
      withinBounds = false;
      return; // NO mutation
    }

    // Bug-7397 R12-2: read the CURRENT footer cell before mutating. Only a
    // footer we can positively identify as ours is moved/rewritten: anything
    // else below the table (a user's note, a total, or nothing) is left alone
    // rather than overwritten with a manufactured footer.
    //
    // Bug-8340 (R12 review finding 3): the SAME read also has to answer "is the
    // ground we are about to grow into free?". A refresh that returns more rows
    // resizes over whatever occupies the rows below the old table, and until now
    // destroyed the user's own notes/subtotals silently while reporting a clean
    // success. The probe covers every row this rewrite newly CLAIMS -- from the
    // row after the old body through the new footer row -- so a growth into
    // occupied cells can be refused instead of overwriting them.
    const claimEndRow = Math.max(oldFooterRow, newFooterRow);
    const probe = sheet.getRangeByIndexes(
      oldFooterRow, startCol, claimEndRow - oldFooterRow + 1, colCount,
    );
    // Bug-7397 R12 review round 2, finding 2: load FORMULAS as well as values.
    // A user formula currently evaluating to "" (e.g. `=IF(A1>0,A1,"")`) reads
    // back as an empty VALUE, so a values-only probe would call the row empty
    // and destroy the formula -- the exact silent-loss class Bug-8340 closes,
    // surviving through the one input shape the probe could not see.
    // Bug-8344 correction: this comment previously claimed the insert-side
    // overwrite-confirm probes "have always loaded both channels". They had
    // not — all four loaded `values` only, and the false assurance is part of
    // why the gap survived here for so long. They now do, through the shared
    // `rangeHasContent` helper in `insertGuard.ts`. This probe keeps its own
    // loop because row 0 carries a footer exemption the shared helper has no
    // concept of.
    probe.load('values,formulas');
    // Bug-7397 R12-2: the vacated footer row becomes a data row on growth, so
    // its grey/italic styling must go. Bug-8421: copying the body's font colour
    // does not work -- Office.js reports Excel's automatic colour as "#000000",
    // so the copy wrote an explicit black that does not invert over a dark
    // table style. The row's own formats are cleared instead, so the table
    // style shows through as on every other body row, and only the number
    // formats are copied back from the last surviving body row.
    const bodyStyleRef = oldBodyRows > 0
      ? sheet.getRangeByIndexes(oldFooterRow - 1, startCol, 1, colCount)
      : null;
    bodyStyleRef?.load('numberFormat');
    await context.sync();
    const probeValues: unknown[][] = (probe.values as unknown[][]) ?? [];
    const probeFormulas: unknown[][] = (probe.formulas as unknown[][]) ?? [];
    const probedFooter: unknown = probeValues[0]?.[0];
    const existingFooter: string | null = isProvenanceFooter(probedFooter) ? probedFooter : null;

    if (newBodyRows > oldBodyRows) {
      // Growth. Row 0 of the probe is the old footer row: it is ours to reuse
      // when it holds our footer, and part of the claim otherwise. Every other
      // probed row is ground we did not previously occupy.
      const occupied = probeValues.some((line, rowOffset) =>
        (line ?? []).some((cell, colOffset) => {
          if (rowOffset === 0 && colOffset === 0 && existingFooter !== null) return false;
          if (cell !== null && cell !== undefined && cell !== '') return true;
          // A formula that currently renders empty still owns the cell.
          const formula = probeFormulas[rowOffset]?.[colOffset];
          return typeof formula === 'string' && formula !== '';
        }),
      );
      if (occupied) {
        occupiedGrowthZone = true;
        return; // NO mutation -- the caller skips honestly with a reason.
      }
    }

    // Bug-7397 R10-1: rewrite IN PLACE (no delete/shift). resize() only
    // redefines the table boundary; it does not insert or shift worksheet rows.
    const newTableRange = sheet.getRangeByIndexes(startRow, startCol, 1 + newBodyRows, colCount);
    if (previousPopulation) await retireTableDrillPopulation(context, table.id, previousPopulation);
    mutationsQueued = true; // from here on, a sync failure can leave the sheet changed
    table.resize(newTableRange);
    if (existingFooter !== null && oldFooterRow < newFooterRow) {
      // Restore the body's formatting before writing typed values into the old footer row.
      const vacated = sheet.getRangeByIndexes(oldFooterRow, startCol, 1, colCount);
      vacated.clear(Excel.ClearApplyTo.formats);
      if (bodyStyleRef) vacated.numberFormat = bodyStyleRef.numberFormat;
    }
    // The final data chunk shares the sync with the excess clear and footer.
    await writeWorksheetRows(context, sheet, startRow + 1, startCol, rows, {
      ...formats, existingNumberFormats: 'refresh',
      growth: { firstRow: oldBodyRows, formats: bodyStyleRef?.numberFormat?.[0] ?? [] },
    });
    if (oldBodyRows > newBodyRows) {
      // Clear the contents of rows the (now smaller) table no longer covers --
      // within the declared/locked rectangle (asserted above).
      const excess = sheet.getRangeByIndexes(startRow + 1 + newBodyRows, startCol, oldBodyRows - newBodyRows, colCount);
      excess.clear(Excel.ClearApplyTo.contents);
    }

    // Bug-7397 R12-2: move + rewrite the footer in the SAME batch as the resize.
    // On GROWTH the old footer cell is inside the new body and is overwritten by
    // result data, so only the new position needs writing. On SHRINK the old
    // position lies one row below the cleared excess block, so it needs an
    // explicit clear before the footer is written at its new (higher) row.
    // Queued after the excess clear, because on a shrink the new footer row IS
    // the first excess row.
    if (existingFooter !== null) {
      if (oldFooterRow > newFooterRow) {
        // SHRINK: the old footer row leaves the table entirely. Clear
        // ClearApplyTo.all, not .contents -- Bug-7397 R12 review finding 4:
        // clearing contents alone leaves an empty grey/italic/9pt row sitting
        // below the table forever.
        sheet.getRangeByIndexes(oldFooterRow, startCol, 1, colCount).clear(Excel.ClearApplyTo.all);
      }
      // DR-01 (Bug-10260): rewrite the footer for THIS result -- persona,
      // completeness and the PARTIAL marker/styling -- not just its date.
      const footerRange = sheet.getRangeByIndexes(newFooterRow, startCol, 1, colCount);
      const footerText = footer.text(existingFooter);
      footerRange.getCell(0, 0).values = [[footerText]];
      footerRange.format.font.italic = FOOTER_FONT_ITALIC;
      footerRange.format.font.size = FOOTER_FONT_SIZE;
      footerRange.format.font.color = footer.partial ? PARTIAL_FOOTER_FONT_COLOR : FOOTER_FONT_COLOR;
      footerRange.format.font.bold = footer.partial;
    }

    await context.sync();
    footerWritten = existingFooter !== null;
    if (footerWritten) {
      // Bug-13214: native Excel auto-expands a table over a value written in
      // the row directly below it, so the footer just written became a body
      // row and the next refresh deleted it. Fit the table back to the result
      // after the footer write commits, as insertion does (Bug-10187).
      table.resize(newTableRange);
      await context.sync();
    }
    });
  } catch (err) {
    // Bug-7397 R12-R4-2: distinguish "nothing was touched" from "the batch
    // failed after the resize/values were already applied".
    if (mutationsQueued) throw new PartialRewriteError(err);
    throw err;
  }
  if (sheetProtected) return { kind: 'sheet-protected' };
  if (!withinBounds) return { kind: 'out-of-bounds' };
  if (occupiedGrowthZone) return { kind: 'growth-zone-occupied' };
  return { kind: 'written', footerWritten };
}

/**
 * Write back the refreshed table's provenance. Returns true on success, false
 * if the write-back failed. Bug-7397 R6: the caller (refreshTable) MUST already
 * hold this table's lock, so this uses setTableMetadataWithinLock (the
 * non-locking writer) to avoid re-entrant deadlock. A failure is RETURNED, not
 * swallowed, so refreshTable can surface an honest warning.
 *
 * DR-01 (Bug-10260): persona, result id and completeness are REPLACED with the
 * refresh's own values (an absent result id clears the old one). Keeping the
 * insert-time values labelled new data with an earlier result's identity.
 */
async function updateTableProvenance(
  rangeAddress: string,
  existingMetadata: Partial<TableMetadata>,
  refreshed: {
    // Bug-7397 R12-2: the SAME instant written into the sheet's provenance
    // footer, so the visible date and the stored date can never disagree.
    timestamp: string;
    personaId: string | undefined;
    drillPopulation: string | undefined;
    dimensionColumns: string | undefined;
    deployedVersionId: string | undefined;
    factGroupId: string | undefined;
    resultId: string | undefined;
    resultCompleteness: TableMetadata['resultCompleteness'];
    dateTypes: TableMetadata['dateTypes'];
  },
): Promise<boolean> {
  try {
    await setTableMetadataWithinLock(rangeAddress, {
      ...existingMetadata,
      ...refreshed,
      pluginVersion: existingMetadata.pluginVersion || '1.0',
    } as TableMetadata);
    return true;
  } catch {
    return false;
  }
}

/**
 * Refresh only PivotTables backed by tables updated in this operation.
 *
 * DR-05 (Bug-10264): each PivotTable is refreshed and synced on its own so one
 * failure is attributed to that PivotTable and does not hide the others. The
 * failures come back as warnings; the caller keeps the table refresh result.
 */
async function refreshPivotTables(refreshed: Set<string>): Promise<{ name: string; reason: string }[]> {
  if (typeof Excel === 'undefined') return [];

  const warnings: { name: string; reason: string }[] = [];
  let discoveryIncomplete = false;
  try {
    await Excel.run(async (context) => {
      const pivots = context.workbook.pivotTables;
      pivots.load('items/name');
      await context.sync();
      if (!pivots.items.length) return;
      if (typeof Office === 'undefined' || !Office.context?.requirements?.isSetSupported('ExcelApi', '1.15')) {
        discoveryIncomplete = true;
        return;
      }
      for (const pt of pivots.items) {
        try {
          const type = pt.getDataSourceType();
          await context.sync();
          if (type.value !== 'LocalTable') continue;
          const source = pt.getDataSourceString();
          await context.sync();
          if (!refreshed.has(source.value)) continue;
        } catch {
          discoveryIncomplete = true;
          continue;
        }
        try {
          pt.refresh();
          await context.sync();
        } catch {
          warnings.push({ name: pt.name, reason: strings.tableRefresh.pivotRefreshFailedWarning });
        }
      }
    });
  } catch {
    discoveryIncomplete = true;
  }
  if (discoveryIncomplete) {
    warnings.push({
      name: strings.tableRefresh.pivotListFailedName,
      reason: strings.tableRefresh.pivotListFailedWarning,
    });
  }
  return warnings;
}
