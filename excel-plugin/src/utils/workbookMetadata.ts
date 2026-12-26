import { parseA1Cell, splitA1Address, splitA1Range, canonicalCellRef, cellA1, quoteSheetRef } from './a1';
export { quoteSheetRef };

/**
 * Workbook metadata persistence for inserted tables.
 * Stores project, model, query, and plugin metadata on tables
 * using Excel custom properties and hidden named ranges.
 */

import { rangesOverlap, type CellRange } from './insertGuard';
import { copyWorkbookScope } from './storage';

const METADATA_PREFIX = '__tessallite_';
/** Name suffix of the record entry that holds the Excel table's id. */
const TABLE_ID_SUFFIX = '__table_id';

/**
 * Bug-7397: Office.js `NamedItem.comment` is capped at 255 characters. Table
 * provenance is stored as `key=value` comments; `semanticQuery` in particular
 * is `JSON.stringify(query)` and easily exceeds the cap for a query with a few
 * measures/dimensions/filters. Over-length assignment is either rejected (the
 * add is wrapped in a swallow-all try) or silently truncated, so a Refresh or
 * Drill that reads `metadata.semanticQuery` (useExcel.ts, tableRefresh.ts —
 * where it is `JSON.parse`d) silently loses ALL provenance for that table.
 *
 * Fix: values whose `key=value` comment would exceed the cap are CHUNKED across
 * additional sequenced named items and reassembled on read. Short values keep
 * the exact single-comment form, so existing workbooks and the read path are
 * unchanged.
 */
export const MAX_COMMENT_LENGTH = 255;

/**
 * Chunking is marked by the item NAME, never by a value sentinel: an over-long
 * value writes a head item `<key>__chunks=<N>` plus N chunk items
 * `<key>__cI=<piece>`. Keying on the name avoids embedding any marker byte in
 * the stored value -- a control byte (e.g. U+0001) is not a legal XML 1.0
 * character and would not survive an OOXML save/reopen, so a value sentinel
 * could not be relied on. It also makes value/marker confusion impossible.
 */
const CHUNKS_SUFFIX = '__chunks';

/** Suffix (appended to the metadata key) naming the i-th chunk item. */
function chunkKey(key: string, i: number): string {
  return `${key}__c${i}`;
}

/**
 * Split `value` into pieces whose UTF-16 length does not exceed `size`, WITHOUT
 * ever cutting a surrogate pair. Iterating a string yields whole code points, so
 * a non-BMP character (emoji, some CJK) -- length 2 in UTF-16 -- is kept intact.
 * A lone surrogate is unencodable in workbook XML and would fail the comment
 * assignment (losing the whole batch) or be replaced with U+FFFD (corrupting
 * the reassembled JSON).
 */
export function splitByCodePoints(value: string, size: number): string[] {
  const chunks: string[] = [];
  let current = '';
  for (const cp of value) {
    if (current.length + cp.length > size && current.length > 0) {
      chunks.push(current);
      current = '';
    }
    current += cp;
  }
  if (current.length > 0) chunks.push(current);
  return chunks;
}

/**
 * Encode one metadata entry into the named-item comment(s) needed to persist it
 * without exceeding {@link MAX_COMMENT_LENGTH}. Returns `{ suffix, comment }`
 * pairs; each becomes a named item `<prefix><rangeKey>_<suffix>`. A value that
 * fits stays a single `key=value` comment (backward compatible); an over-long
 * value emits a `<key>__chunks=<N>` head plus N `<key>__cI=<piece>` items.
 *
 * The per-chunk envelope `<key>__cI=` reserves up to 6 index digits, so every
 * emitted comment is <= the cap for any reachable value size (1e6 chunks would
 * be > 200 MB of value; Excel caps sheets long before that).
 */
export function encodeMetadataEntry(
  key: string,
  value: string,
): { suffix: string; comment: string }[] {
  const single = `${key}=${value}`;
  if (single.length <= MAX_COMMENT_LENGTH) {
    return [{ suffix: key, comment: single }];
  }
  const envelope = key.length + '__c'.length + 6 + 1; // 6 index digits + '='
  // Bug-7397 fix #5: if the key is so long that even an empty chunk would
  // produce an over-length comment, chunking cannot stay within the 255-char
  // cap. Return the value unchunked so Office.js rejects the over-length
  // comment loudly (honest failure) rather than emitting N chunks each
  // silently exceeding the cap (Math.max(1,...) floored to 1 char of content
  // but the envelope alone already exceeds 255).
  const budget = MAX_COMMENT_LENGTH - envelope;
  if (budget < 1) {
    return [{ suffix: key, comment: single }];
  }
  const size = budget;
  const chunks = splitByCodePoints(value, size);
  const out: { suffix: string; comment: string }[] = [
    { suffix: `${key}${CHUNKS_SUFFIX}`, comment: `${key}${CHUNKS_SUFFIX}=${chunks.length}` },
  ];
  chunks.forEach((chunk, i) => {
    const ck = chunkKey(key, i);
    out.push({ suffix: ck, comment: `${ck}=${chunk}` });
  });
  return out;
}

/**
 * Reassemble any chunked values in a raw `key -> value` metadata map (mutates
 * and returns it). For each `<key>__chunks=<N>` head, the `<key>__cI` pieces are
 * concatenated into `<key>` and the head + chunk entries removed. The head is
 * ALWAYS removed so it never leaks to callers. Reassembly happens only when
 * EVERY expected chunk is present: a missing chunk leaves `<key>` absent (an
 * honest "no provenance" skip) rather than collapsing to `''` (which would break
 * `JSON.parse` on the refresh/drill path). Idempotent -- a second call is a
 * no-op because the heads are already gone. Non-chunked keys are untouched.
 */
export function reassembleChunkedMetadata(
  raw: Record<string, string>,
): Record<string, string> {
  for (const key of Object.keys(raw)) {
    if (!key.endsWith(CHUNKS_SUFFIX)) continue;
    const base = key.slice(0, -CHUNKS_SUFFIX.length);
    const rawCountStr = raw[key];
    delete raw[key];
    if (base && base in raw) {
      // Bug-7397 F-1 DEFENSE IN DEPTH (not the primary fix -- see the
      // per-range write lock in setTableMetadata, which serializes writers
      // for the same table and is what actually closes the concurrency race
      // this comment used to describe). This branch only matters for debris
      // left behind by a PRE-fix build (or any future write path that bypasses
      // the lock): if BOTH a plain `<base>` value and a `<base>__chunks` head
      // coexist, we cannot tell from the stored data alone which one was
      // written more recently (a plain value is not necessarily the newer
      // write -- treating it as such is provably wrong for some writer
      // orderings, so this must never be the only guard). Preferring the
      // plain value here is a deliberate, bounded choice: it avoids handing
      // callers a reassembled value built from a POSSIBLY-INCOMPLETE stale
      // chunk set, and it still lets the orphan sweep below clean up the
      // headless `<base>__cI` debris either way.
      continue;
    }
    // Bug-7397 fix #2: validate the FULL string is a non-negative integer.
    // parseInt('2abc', 10) silently returns 2 (partial parse); Number('1e9')
    // returns 1000000000 (scientific notation). Both are wrong for a chunk
    // count. Only a pure-digit string is accepted; anything else is treated
    // as absent/corrupt (honest skip, never silently-wrong reassembly).
    if (!base || !/^\d+$/.test(rawCountStr)) continue;
    const count = Number(rawCountStr);
    if (!Number.isFinite(count) || count < 1) continue;
    const parts: string[] = [];
    let complete = true;
    for (let i = 0; i < count; i++) {
      const ck = chunkKey(base, i);
      if (!(ck in raw)) { complete = false; break; }
      parts.push(raw[ck]);
    }
    if (!complete) {
      // A chunk is missing (e.g. a partially-deleted named-item set, or a
      // corrupt/huge parsed `count`). Do NOT reassemble (that would corrupt
      // the value). Cleanup of the orphan chunk entries is left ENTIRELY to
      // the symmetric orphan sweep below, which scans the keys actually
      // PRESENT in `raw` (a regex over real entries) rather than looping up to
      // the parsed `count` -- a malformed `__chunks` value (e.g. a huge
      // garbage number) would otherwise spin issuing deletes for keys that
      // were never written, for as long as `count` says. <base> stays absent
      // -> honest "no provenance" skip.
      continue;
    }
    for (let i = 0; i < count; i++) delete raw[chunkKey(base, i)];
    raw[base] = parts.join('');
  }
  // Symmetric orphan sweep: any `<base>__cI` still present after head processing
  // has NO valid `<base>__chunks` head (head named-item lost, or its comment
  // parsed non-numeric). Drop it too, so debris from a partially-deleted set
  // never leaks to callers or gets re-persisted by the refresh path
  // (tableRefresh.updateTableTimestamp spreads the returned metadata). No real
  // TableMetadata field name ends with `__cN`, so only our chunk writer matches.
  for (const key of Object.keys(raw)) {
    if (/__c\d+$/.test(key)) delete raw[key];
  }
  return raw;
}

// F-26: TTL cache of table records, so a selection change does not reload
// every named item of the workbook. Keyed by the table's record key (see
// tableRecordKey): one entry per table, however the caller addressed it. Only
// the stored record is cached; the table's position is read live on every
// call, because the user can move it (rename the sheet, insert a column
// before it) between two reads.
const _metadataCache = new Map<string, { data: Record<string, string>; ts: number }>();
const METADATA_CACHE_TTL_MS = 30_000;

// Bug-7397 F-1 (round-3 deep-review finding): a read that STARTS before a
// write, spans a host round trip, and resolves AFTER the write committed and
// invalidated holds a snapshot that is stale by construction. A global
// monotonic epoch closes this: getTableMetadata captures the epoch before
// starting its read; if ANY invalidation happens while that read is in flight,
// its result is discarded rather than cached. Global (not per-table) is a
// deliberate simplification -- over-invalidating costs one extra cache miss.
let _metadataCacheEpoch = 0;

function cacheMetadata(
  recordKey: string,
  data: Record<string, string>,
  epochAtReadStart: number,
): void {
  if (epochAtReadStart !== _metadataCacheEpoch) return; // an invalidation raced this read; never cache a stale snapshot
  _metadataCache.set(recordKey, { data: { ...data }, ts: Date.now() });
}

/** Drop the cached record of one table, and cancel any read in flight. */
function invalidateMetadataCacheForRangeKey(recordKey: string): void {
  // Bump the epoch UNCONDITIONALLY: an in-flight read that has not cached yet
  // still needs to be cancelled by this invalidation.
  _metadataCacheEpoch++;
  _metadataCache.delete(recordKey);
}

export function invalidateMetadataCache(): void {
  _metadataCacheEpoch++;
  _metadataCache.clear();
}

export interface TableMetadata {
  projectId?: string;
  modelId?: string;
  personaId?: string;
  deployedVersionId?: string;
  drillPopulation?: string;
  factGroupId?: string;
  conversationId?: string;
  turnId?: string;
  semanticQuery?: string;
  columnHeaders?: string;
  measureColumns?: string;
  dimensionColumns?: string;
  /** JSON NULL and empty-text captions used to encode drillable worksheet rows. */
  drillMemberLabels?: string;
  /** Composed dimension identities and grains, keyed by technical column name. */
  dimensionIdentities?: string;
  /** JSON array of Excel date types aligned to columnHeaders, for drill coordinates. */
  dateTypes?: string;
  /**
   * Bug-10302: why this table carries no per-cell measure/dimension maps, when
   * that is a deliberate product limit rather than a missing write. Read by
   * `cellContext` so the drill button can name the actual reason instead of the
   * generic "no resolvable measure id". Current value: `pivoted_cross_tab`.
   */
  drillUnavailableReason?: string;
  resultId?: string;
  resultCompleteness?: 'complete' | 'partial' | 'unknown';
  pluginVersion: string;
  timestamp: string;
  /**
   * Bug-8424: set by {@link getTableMetadata} when the underlying `Excel.run`
   * threw, so a caller can tell "this table genuinely carries no Tessallite
   * provenance" from "we could not read its provenance this time". Synthetic
   * and never persisted — `setTableMetadata` skips every `_`-prefixed key.
   */
  _metadataFetchFailed?: true;
  /**
   * Set by {@link getTableMetadata} when a record written by an earlier
   * version of the add-in refers to this table's range but cannot be proved
   * to be this table's. Synthetic and never persisted.
   */
  _legacyRecordUnproven?: 'true';
}

/**
 * Bug-8424: did this metadata read FAIL, as opposed to come back genuinely
 * empty? Exported so the producer (`getTableMetadata`) and every consumer
 * agree on one predicate instead of each re-testing the raw key.
 */
export function isMetadataFetchFailure(metadata: Partial<TableMetadata>): boolean {
  return metadata._metadataFetchFailed === true;
}

/**
 * Extract the sheet name and start cell from a range address.
 * E.g. "Sheet1!A1:D10" -> { sheetName: "Sheet1", startCell: "A1", endCell: "D10" }
 */
function parseRangeAddress(rangeAddress: string): { sheetName: string; startCell: string; endCell: string } {
  const address = splitA1Address(rangeAddress);
  const quotedRange = address.quoted && address.rangeRef.length > 0;
  // Keep the historic unqualified/malformed metadata-key fallback unchanged.
  if (!address.qualified || (!quotedRange && address.sheetRef.includes('!'))) {
    const cell = canonicalCellRef(rangeAddress);
    return { sheetName: '', startCell: cell, endCell: cell };
  }
  const rangePart = address.rangeRef || address.sheetRef;
  const [start, end] = splitA1Range(rangePart);
  return {
    sheetName: quotedRange ? address.sheetName : address.sheetRef,
    startCell: canonicalCellRef(start || rangePart),
    endCell: canonicalCellRef(end || start || rangePart),
  };
}

/**
 * A short, stable token for a sheet name, used in the cell-block lock keys
 * (see cellBlockKeys) so sheets like "Q1 Report" or names containing "_" give
 * a well-formed key. Case-preserving: Office returns one casing for a sheet
 * name in every address it reports.
 */
export function hashSheetName(sheetName: string): string {
  return `s${djb2(sheetName)}`;
}

/** Deterministic base-36 djb2 hash: a short token that is a legal name part. */
function djb2(text: string): string {
  let h = 5381;
  for (let i = 0; i < text.length; i++) {
    h = ((h << 5) + h + text.charCodeAt(i)) >>> 0;
  }
  return h.toString(36);
}

/**
 * The key a table's record is stored under: derived from the Excel table's own
 * id, which stays the same when the table is renamed, its sheet is renamed or
 * columns are inserted before it. A key built from the sheet name and start
 * cell lost the record on any of those edits. The id itself is stored in the
 * record (`__table_id`) and checked on read, so two ids that hash alike can
 * never share a record.
 */
export function tableRecordKey(tableId: string): string {
  return `t${djb2(tableId)}`;
}

/** An Excel table found at a worksheet address, with its live extent. */
export interface LiveTable {
  id: string;
  /** The table's current range address, header row included. */
  address: string;
  /** The table's current top-left cell, e.g. "B1". */
  startCell: string;
}

/**
 * The Excel table whose current range contains the first cell of
 * `rangeAddress`, read from the workbook now, or null when no table covers it.
 */
export async function findTableAt(
  context: Excel.RequestContext,
  rangeAddress: string,
): Promise<LiveTable | null> {
  const { sheetName, startCell } = parseRangeAddress(rangeAddress);
  const sheet = sheetName
    ? context.workbook.worksheets.getItem(sheetName)
    : context.workbook.worksheets.getActiveWorksheet();
  const tables = sheet.tables;
  tables.load('items/id');
  await context.sync();
  if (tables.items.length === 0) return null;
  const ranges = tables.items.map(table => {
    const range = table.getRange();
    range.load('address');
    return range;
  });
  await context.sync();
  const cell = parseCellRef(startCell);
  for (let i = 0; i < ranges.length; i++) {
    const bounds = rangeRowColBounds(ranges[i].address);
    if (cell.row >= bounds.startRow && cell.row <= bounds.endRow
      && cell.col >= bounds.startCol && cell.col <= bounds.endCol) {
      const address = ranges[i].address;
      return { id: tables.items[i].id, address, startCell: parseRangeAddress(address).startCell };
    }
  }
  return null;
}


/**
 * Parse a cell reference like "A1" into { col: 0, row: 0 } (0-indexed).
 */
function parseCellRef(cell: string): { col: number; row: number } {
  return parseA1Cell(cell) ?? { col: 0, row: 0 };
}

/**
 * Bug-7397 R6: per-table MUTUAL-EXCLUSION lock (the primary correctness
 * mechanism for the task-pane concurrency race).
 *
 * Rounds 1-5 tried to DETECT staleness after the fact (a plain-key-wins
 * heuristic, then a global invalidation epoch, then a per-table version map
 * re-checked at read time). Three consecutive external cross-family gates
 * rejected every variant for the same structural reason: a detector has a
 * sampling-instant gap. A signal sampled AFTER a host read cannot see a write
 * that landed DURING the read; a re-read on mismatch has no fixpoint (a second
 * write during the re-read is uncaught); and the whole class is blind to the
 * insert path's DATA write, which happens before any version is bumped.
 *
 * The fix is exclusion, not detection: neither operation may begin touching a
 * table that the other is currently touching. This lock serializes the ENTIRE
 * per-table operation on BOTH sides of the race:
 *   - INSERT (useExcel.ts): the cell-data write (insertResultTable) AND the
 *     provenance write (setTableMetadataWithinLock) run as ONE critical
 *     section under the table's lock.
 *   - REFRESH (tableRefresh.ts): reading current metadata, executing the
 *     query, rewriting the table body, and writing back metadata run as ONE
 *     critical section under the SAME table's lock.
 * So an insert's data write can no longer land inside a refresh's delete/add
 * sequence, and a refresh can no longer act on a snapshot a concurrent insert
 * has already superseded.
 *
 * The mechanism is a per-`rangeKey` promise chain: each acquirer queues its
 * `fn` behind whatever call is already pending for that same table. Because
 * the chain is threaded through `.then`, it genuinely serializes across every
 * `await` INSIDE `fn` -- including a live `Excel.run` host round trip -- not
 * merely a synchronous block: the next acquirer's `fn` cannot start until this
 * acquirer's returned promise settles. A concurrent acquirer for the same
 * table therefore WAITS (it does not fail, drop, or overwrite) until the
 * in-flight operation completes, up to a bounded deadline (see
 * DEFAULT_LOCK_ACQUIRE_TIMEOUT_MS).
 *
 * Bug-7397 R12-3 -- WHAT CAN ACTUALLY WEDGE A LOCK. An earlier revision of this
 * comment claimed a hung `/plugin/execute` network call would hold the blocks.
 * That is FALSE: `tableRefresh.refreshTable` executes the query in its UNLOCKED
 * Phase A (`executeQuery` is awaited before `withTableLocksKeys` is ever
 * called), precisely so a slow server never holds cells. The REAL exposure is a
 * hung OFFICE HOST call inside the locked phase -- an `Excel.run` /
 * `context.sync()` in the rewrite, write-back, or pinned cell-write critical
 * section that never resolves. Nothing in this module can force such a call to
 * return, so a wedged holder stays wedged; what we CAN guarantee is that every
 * subsequent acquirer fails loudly and quickly instead of hanging invisibly.
 * `withRangeWriteLock` therefore bounds only the WAIT, never the critical
 * section: on expiry the waiter abandons its queued `fn` (it is never run
 * afterwards, so no surprise write lands minutes later) and rejects with
 * `LockAcquireTimeoutError`, which callers surface as a "busy, try again"
 * message. Timing out the critical section instead would be unsound -- it would
 * admit a second writer into cells the first may still be mutating, which is
 * exactly the wrong-numbers class this lock exists to prevent.
 *
 * Different tables use different keys and run fully concurrently (no global
 * lock).
 *
 * Every caller lives in this one single-threaded task-pane JS realm
 * (`useExcel.ts`, `tableRefresh.ts`); the formulas never import this module
 * (pinned by the import-boundary guard in workbookMetadata.test.ts), so one shared
 * `_rangeWriteLocks` Map is sufficient. The `reassembleChunkedMetadata`
 * plain-value preference remains only a bounded defense for debris from a
 * pre-fix build or any future write path that bypasses this lock.
 */
const _rangeWriteLocks = new Map<string, Promise<unknown>>();

/**
 * Bug-7397 R12-3: raised when an acquirer gave up WAITING for a cell block.
 * Nothing was written. Callers must surface it as a user-visible "this is
 * taking too long, try again" outcome -- never swallow it into a silent no-op
 * (silence is indistinguishable from a broken feature) and never proceed with
 * the write (that would defeat the exclusion the lock exists to provide).
 */
export class LockAcquireTimeoutError extends Error {
  readonly rangeKey: string;
  constructor(rangeKey: string) {
    super(`Timed out waiting for workbook cell-block lock "${rangeKey}"`);
    this.name = 'LockAcquireTimeoutError';
    this.rangeKey = rangeKey;
  }
}

/**
 * Bug-7397 R12-3: how long an acquirer waits for a held cell block before
 * giving up. Sized for the slowest legitimate holder -- a locked critical
 * section is only Office host round trips (a resize + values write + a
 * named-item batch); the network query already ran unlocked. A wait longer than
 * this means the holder is wedged (a `context.sync()` that never resolved), and
 * a user staring at a frozen button learns nothing, so we fail loudly instead.
 */
export const DEFAULT_LOCK_ACQUIRE_TIMEOUT_MS = 20_000;

function withRangeWriteLock<T>(
  rangeKey: string,
  fn: () => Promise<T>,
  // Absolute epoch-ms deadline for ACQUISITION (shared across a multi-key
  // acquisition so the whole set is bounded, not each key independently).
  // Omitted = wait indefinitely (kept only for internal callers that are
  // already inside a bounded outer acquisition).
  deadline?: number,
): Promise<T> {
  // Is anyone (possibly) still holding this key? When the map has no entry the
  // key is genuinely free: `enter` runs on the very next microtask, there is
  // nothing to wait FOR, and arming an acquisition timer would only add a
  // promise hop to the uncontended path (which is the overwhelmingly common
  // one). The timeout exists for CONTENTION, so only contention arms it.
  const contended = _rangeWriteLocks.has(rangeKey);
  const prior = _rangeWriteLocks.get(rangeKey) ?? Promise.resolve();
  let abandoned = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const clearTimer = (): void => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  // The queued critical section. If the waiter already gave up, it must NOT
  // run: the user was told the operation did not happen, so a write landing
  // whenever the wedged holder eventually frees the key would be a surprise
  // mutation. Rejecting instead keeps the chain moving for the NEXT acquirer.
  const enter = (): Promise<T> => {
    if (abandoned) return Promise.reject(new LockAcquireTimeoutError(rangeKey));
    clearTimer(); // the wait is over; the critical section itself is never timed out
    return fn();
  };

  // Chain after the prior holder for this table regardless of whether it
  // succeeded or failed, so one acquirer's error can never wedge the queue for
  // the next one.
  const chained = prior.then(enter, enter);
  const tracked = chained.catch(() => undefined);
  _rangeWriteLocks.set(rangeKey, tracked);
  // Once this operation settles, drop the map entry IF nothing else queued
  // behind it in the meantime -- otherwise the map would retain one resolved
  // promise per table ever touched, for the life of the task pane.
  void tracked.finally(() => {
    clearTimer();
    if (_rangeWriteLocks.get(rangeKey) === tracked) {
      _rangeWriteLocks.delete(rangeKey);
    }
  });

  if (deadline === undefined || !contended) return chained;

  return new Promise<T>((resolve, reject) => {
    timer = setTimeout(() => {
      timer = null;
      abandoned = true;
      reject(new LockAcquireTimeoutError(rangeKey));
    }, Math.max(0, deadline - Date.now()));
    // `enter` runs on a microtask when the key is free, so it always clears the
    // timer before a macrotask timer callback could fire.
    chained.then(
      (value) => { clearTimer(); resolve(value); },
      (err) => { clearTimer(); reject(err); },
    );
  });
}

/**
 * Bug-7397 R6/R9: acquire ONE lock by a PRE-COMPUTED key and run `fn` holding
 * it. The key namespace is the spatial CELL BLOCK (see cellBlockKeys) -- every
 * operation touching a set of cells locks the blocks covering them, so
 * operations on overlapping cells share a key by construction. NOT re-entrant:
 * code inside `fn` must never re-acquire the SAME key (or call the self-locking
 * `setTableMetadata` for overlapping cells) -- it would deadlock behind its own
 * unsettled promise. Use `setTableMetadataWithinLock` for a nested metadata
 * write. Callers almost always use `withTableLocksKeys` (a whole block set).
 */
export function withTableLockKey<T>(
  rangeKey: string,
  fn: () => Promise<T>,
  deadline?: number,
): Promise<T> {
  return withRangeWriteLock(rangeKey, fn, deadline);
}

/** A written rectangle in 0-indexed row/col terms (the insert's full extent). */
export interface TargetRect {
  startRow: number;
  startCol: number;
  rowCount: number;
  colCount: number;
}

/**
 * Bug-7397 R9: SPATIAL BLOCK LOCK size. The sheet grid is partitioned into
 * fixed BLOCK_SIZE x BLOCK_SIZE cell blocks; a lock key names one block. This
 * is the key insight that ends the detector class the first 8 rounds cycled
 * through (version -> epoch -> __table_range -> reserve): lock keys derive from
 * the CELLS an operation touches, not from table identities. Two operations
 * whose rectangles overlap NECESSARILY share at least one block, so they
 * acquire a common key and are mutually excluded BY CONSTRUCTION -- no
 * after-the-fact signal to publish and re-read, no sampling-instant gap.
 * Rectangles more than BLOCK_SIZE cells apart fall in different blocks and run
 * concurrently. This is COARSER than the old per-table guarantee: two DIFFERENT
 * tables closer than BLOCK_SIZE (e.g. Sheet1!A1:D5 and Sheet1!F1:J5 both in
 * block 0,0) now serialize. That is a deliberate correctness-over-concurrency
 * trade -- refreshes/inserts are user-initiated and rare, and false
 * serialization only ever makes one wait, never corrupts. A table costs
 * ceil(rows/BLOCK) x ceil(cols/BLOCK) keys -- small for realistic sizes.
 */
const BLOCK_SIZE = 64;

/**
 * Bug-7397 R9: the sorted, de-duplicated block-lock keys covering the cell
 * rectangle [startRow..endRow] x [startCol..endCol] on `sheetName`. Sorting
 * makes multi-block acquisition deadlock-free (every acquirer takes blocks in
 * the same total order).
 */
export function cellBlockKeys(
  sheetName: string,
  startRow: number,
  startCol: number,
  endRow: number,
  endCol: number,
): string[] {
  const h = hashSheetName(sheetName);
  const r0 = Math.floor(Math.min(startRow, endRow) / BLOCK_SIZE);
  const r1 = Math.floor(Math.max(startRow, endRow) / BLOCK_SIZE);
  const c0 = Math.floor(Math.min(startCol, endCol) / BLOCK_SIZE);
  const c1 = Math.floor(Math.max(startCol, endCol) / BLOCK_SIZE);
  const keys: string[] = [];
  for (let br = r0; br <= r1; br++) {
    for (let bc = c0; bc <= c1; bc++) {
      keys.push(`${h}#b${br}_${bc}`);
    }
  }
  return keys.sort();
}

/** Block-lock keys covering the cells of a range ADDRESS (e.g. 'Sheet1!A1:D10'). */
export function blockKeysForAddress(rangeAddress: string): string[] {
  const { sheetName, startCell, endCell } = parseRangeAddress(rangeAddress);
  const s = parseCellRef(startCell);
  const e = parseCellRef(endCell);
  return cellBlockKeys(sheetName, s.row, s.col, e.row, e.col);
}

/** 0-indexed inclusive row/col bounds of a range ADDRESS (normalised so end >= start). */
export function rangeRowColBounds(rangeAddress: string): { startRow: number; startCol: number; endRow: number; endCol: number } {
  const { startCell, endCell } = parseRangeAddress(rangeAddress);
  const s = parseCellRef(startCell);
  const e = parseCellRef(endCell);
  return {
    startRow: Math.min(s.row, e.row),
    startCol: Math.min(s.col, e.col),
    endRow: Math.max(s.row, e.row),
    endCol: Math.max(s.col, e.col),
  };
}

/** Block-lock keys covering a TargetRect (rowCount x colCount from a start cell). */
export function blockKeysForRect(sheetName: string, rect: TargetRect): string[] {
  return cellBlockKeys(
    sheetName,
    rect.startRow,
    rect.startCol,
    rect.startRow + Math.max(1, rect.rowCount) - 1,
    rect.startCol + Math.max(1, rect.colCount) - 1,
  );
}

/**
 * Bug-7397 R7/R9: acquire MULTIPLE locks and run `fn` holding all of them.
 * Keys are sorted internally so every acquirer takes them in the same total
 * order -- that makes multi-key acquisition deadlock-free even when two
 * operations request overlapping-but-different key sets. Nested
 * `withTableLockKey` calls chain each key behind whatever holds it, so `fn`
 * runs only once every key is free.
 */
export function withTableLocksKeys<T>(
  rangeKeys: string[],
  fn: () => Promise<T>,
  // Bug-7397 R12-3: acquisition is bounded by ONE deadline spanning the whole
  // key set (not per key), so a caller waiting on five blocks cannot wait 5x
  // the budget. On expiry the returned promise rejects with
  // LockAcquireTimeoutError and `fn` never runs -- nothing is written.
  options?: { timeoutMs?: number },
): Promise<T> {
  const unique = Array.from(new Set(rangeKeys)).sort();
  const deadline = Date.now() + (options?.timeoutMs ?? DEFAULT_LOCK_ACQUIRE_TIMEOUT_MS);
  const acquire = (i: number): Promise<T> =>
    i >= unique.length ? fn() : withTableLockKey(unique[i], () => acquire(i + 1), deadline);
  return acquire(0);
}

/**
 * Persist table provenance. Public, self-locking entry point for STANDALONE
 * callers (a metadata write not already inside a held per-table critical
 * section). Callers that already hold the covering block locks (via `withTableLocksKeys`)
 * (the insert path in useExcel.ts, the refresh write-back in tableRefresh.ts)
 * MUST call `setTableMetadataWithinLock` instead to avoid re-entrant deadlock.
 */
export async function setTableMetadata(
  rangeAddress: string,
  metadata: TableMetadata,
): Promise<void> {
  // Bug-7397 R9: serialize on the CELL BLOCKS this range occupies, so a
  // standalone metadata write cannot interleave with an insert/refresh
  // touching the same cells (they share a block key by construction).
  return withTableLocksKeys(blockKeysForAddress(rangeAddress), () => setTableMetadataWithinLock(rangeAddress, metadata));
}

/**
 * Queue one hidden provenance named item. Bug-7397: provenance items stay OUT
 * of the Name Manager (the module contract says "hidden"); chunking multiplies
 * their count. Hidden names still load via names.load('items/...').
 */
function queueMetadataNameAdd(
  names: Excel.NamedItemCollection,
  sheetRef: string,
  entry: { name: string; comment: string },
): void {
  const namedItem = names.add(entry.name, sheetRef);
  namedItem.comment = entry.comment;
  namedItem.visible = false;
}

/** Retire only the old drill evidence. Keep the query and column maps for retry.
 * Run inside the rewrite's Excel batch and block locks, before queuing any values. */
export async function retireTableDrillPopulation(
  context: Excel.RequestContext, tableId: string, expected: string,
): Promise<void> {
  const key = tableRecordKey(tableId);
  const names = context.workbook.names;
  const prefix = `${METADATA_PREFIX}${key}_drillPopulation`;
  const read = async () => {
    names.load('items/name, items/comment');
    await context.sync();
    return readTableRecord(names.items, key, tableId);
  };
  const before = await read();
  if (before.drillPopulation !== expected) throw new Error('Worksheet drill evidence changed');
  try {
    for (const item of names.items) {
      if (item.name === prefix || item.name.startsWith(prefix + '__')) {
        names.getItemOrNullObject(item.name).delete();
      }
    }
    const after = await read();
    if (after.drillPopulation !== undefined || after.semanticQuery !== before.semanticQuery
        || after.timestamp !== before.timestamp) throw new Error('Could not retire worksheet drill evidence');
  } finally {
    invalidateMetadataCacheForRangeKey(key);
  }
}

/**
 * Bug-7397 R6: the metadata-write core, WITHOUT acquiring the table lock. The
 * caller MUST already hold the covering block locks (via `withTableLocksKeys`). Splitting
 * the lock acquisition out of the write is what lets the insert and refresh
 * paths put the data write AND the metadata write inside ONE critical section
 * (a single held block-lock set) instead of two separate acquisitions with an
 * exploitable gap between them.
 */
export async function setTableMetadataWithinLock(
  rangeAddress: string,
  metadata: TableMetadata,
): Promise<void> {
  let recordKey: string | null = null;
  try {
    await Excel.run(async (context) => {
      // The record belongs to the Excel table at this address, not to the
      // address: it must still be found after the sheet is renamed or the
      // table moves. Range data without a table object has no record.
      const table = await findTableAt(context, rangeAddress);
      if (!table) throw new Error(`No Excel table at ${rangeAddress} to record provenance on`);
      const rangeKey = tableRecordKey(table.id);
      recordKey = rangeKey;

      // Remove old named items for this table range first. Bug-7397: the two
      // context.sync() calls below are the read-then-write pair the module
      // comment above describes; withRangeWriteLock is what actually prevents
      // another writer for this table from interleaving between them.
      const namedItems = context.workbook.names;
      namedItems.load('items/name, items/comment');
      await context.sync();

      const staleNames = namedItems.items
        .filter(item => item.name.startsWith(`${METADATA_PREFIX}${rangeKey}_`))
        .map(item => item.name);

      for (const staleName of staleNames) {
        context.workbook.names.getItemOrNullObject(staleName).delete();
      }

      // Write new metadata entries with deterministic keys. Each named item
      // refers to the table's current range; Excel returns that address with
      // the sheet name quoted where the name needs it (F-025-19).
      const sheetRef = table.address;
      const entries: { name: string; comment: string }[] = [];
      for (const [key, value] of Object.entries(metadata)) {
        // Bug-7397 fix #7: strip synthetic/internal-only keys (e.g.
        // _tableStart) so they are never persisted as named items.
        if (key.startsWith('_') || key === 'drillPopulation') continue;
        if (value !== undefined && value !== null) {
          // Bug-7397: chunk over-length values so no comment exceeds Excel's
          // 255-char cap (which would silently truncate/drop provenance).
          for (const { suffix, comment } of encodeMetadataEntry(key, String(value))) {
            entries.push({ name: `${METADATA_PREFIX}${rangeKey}_${suffix}`, comment });
          }
        }
      }
      // The table's own id, checked on read (see tableRecordKey).
      entries.push({
        name: `${METADATA_PREFIX}${rangeKey}${TABLE_ID_SUFFIX}`,
        comment: `${TABLE_ID_SUFFIX}=${table.id}`,
      });

      // Normal path: every add in ONE batch with the stale deletes above.
      for (const entry of entries) {
        try { queueMetadataNameAdd(context.workbook.names, sheetRef, entry); } catch { /* a host that throws at add() time: skip that entry */ }
      }
      try {
        await context.sync();
      } catch (batchError) {
        // Bug-8423: Office.js reports a duplicate-name failure when the batch
        // SYNCS, not at add(), and rejects the whole batch -- which used to
        // drop every entry of this table's metadata. Office applies a batch in
        // order and stops at the failure, so the stale deletes and the entries
        // before the collision are already in place. Re-read the names and add
        // each missing entry in its own request, so a collision costs only the
        // colliding entry. Excel names are case-insensitive.
        const names = context.workbook.names;
        names.load('items/name');
        await context.sync();
        const present = new Set(names.items.map(item => item.name.toLowerCase()));
        let failed = 0;
        for (const entry of entries) {
          if (present.has(entry.name.toLowerCase())) continue;
          try {
            queueMetadataNameAdd(context.workbook.names, sheetRef, entry);
            await context.sync();
          } catch {
            failed++;
          }
        }
        if (failed === entries.length) throw batchError;
        console.warn('[tessallite] setTableMetadata: batch write failed; wrote the remaining entries one by one:', batchError);
        if (failed > 0 && !metadata.drillPopulation) return;
      }
      // Publish drill authority last. A successful batch alone does not prove
      // that each named item survived individual add failures or collisions.
      if (metadata.drillPopulation) {
        namedItems.load('items/name, items/comment');
        await context.sync();
        const saved = readTableRecord(namedItems.items, rangeKey, table.id);
        for (const [key, value] of Object.entries(metadata)) {
          if (key.startsWith('_') || key === 'drillPopulation' || key === 'dimensionColumns') continue;
          if (saved[key] !== (value == null ? undefined : String(value))) {
            throw new Error(`Incomplete worksheet metadata: ${key}`);
          }
        }
        for (const { suffix, comment } of encodeMetadataEntry('drillPopulation', metadata.drillPopulation)) {
          queueMetadataNameAdd(namedItems, sheetRef, { name: `${METADATA_PREFIX}${rangeKey}_${suffix}`, comment });
        }
        namedItems.load('items/name, items/comment');
        await context.sync();
        if (readTableRecord(namedItems.items, rangeKey, table.id).drillPopulation !== metadata.drillPopulation) {
          throw new Error('Incomplete worksheet drill evidence');
        }
      }
      // The record now stands under the table's id: an earlier-format record
      // of this table is debris. Failing to remove it leaves the new record in
      // place, and the next write tries again.
      try {
        await removeLegacyTableRecords(context, table);
      } catch (cleanupError) {
        console.warn('[tessallite] setTableMetadata: could not remove the earlier-format record:', cleanupError);
      }
    });
  } catch (err) {
    // Bug-7397 fix #4: surface errors instead of swallowing silently. A
    // sync failure after stale-name deletes but before new-name adds means
    // the table lost its old provenance AND got no new one -- callers MUST
    // be able to detect this rather than assuming a silent success.
    if (typeof console !== 'undefined' && console.warn) {
      console.warn('[tessallite] setTableMetadata failed:', err);
    }
    throw err;
  } finally {
    // Bug-7397 F-1: invalidate AFTER this write settles (success or failure),
    // not before it even starts. Invalidating up front used to leave a window
    // where a read landing between the early invalidation and this write's
    // actual completion would re-populate the cache with a transiently-stale
    // value, and nothing would be left to clear it once this write finally
    // commits (Refresh/Drill would then silently use that stale value for up
    // to METADATA_CACHE_TTL_MS). A write that failed before it found its
    // table clears the whole cache instead.
    if (recordKey) invalidateMetadataCacheForRangeKey(recordKey);
    else invalidateMetadataCache();
  }
}

/**
 * Delete the record of the Excel table `tableId`, WITHOUT acquiring locks (the
 * caller holds the block locks of the operation that removed the table). Used
 * when an insert converts an overlapped table to a plain range: the table is
 * gone, so its record would only be debris. Best-effort: a failure is logged,
 * not thrown, because the insert itself has already succeeded.
 */
export async function removeTableMetadataWithinLock(tableId: string): Promise<void> {
  const recordKey = tableRecordKey(tableId);
  try {
    await Excel.run(async (context) => {
      const namedItems = context.workbook.names;
      namedItems.load('items/name');
      await context.sync();
      const staleNames = namedItems.items
        .filter(item => item.name.startsWith(`${METADATA_PREFIX}${recordKey}_`))
        .map(item => item.name);
      for (const staleName of staleNames) {
        context.workbook.names.getItemOrNullObject(staleName).delete();
      }
      await context.sync();
    });
  } catch (err) {
    if (typeof console !== 'undefined' && console.warn) {
      console.warn('[tessallite] removeTableMetadataWithinLock failed:', err);
    }
  } finally {
    invalidateMetadataCacheForRangeKey(recordKey);
  }
}


/**
 * Bug-7397 R8-1: the range address covering the UNION of a table's current
 * extent (`currentAddress`) and the extent it is ABOUT to grow into
 * (`intendedRows` tall x `intendedCols` wide from its start cell). A refresh
 * publishes this claim BEFORE it mutates cells so a concurrent insert into the
 * growth zone sees the (grown) extent and serializes against the refresh.
 */
export function unionTableRangeAddress(
  currentAddress: string,
  intendedRows: number,
  intendedCols: number,
): string {
  const { sheetName, startCell, endCell } = parseRangeAddress(currentAddress);
  const s = parseCellRef(startCell);
  const e = parseCellRef(endCell);
  const intendedEndRow = s.row + Math.max(0, intendedRows - 1);
  const intendedEndCol = s.col + Math.max(0, intendedCols - 1);
  const endRow = Math.max(e.row, intendedEndRow);
  const endCol = Math.max(e.col, intendedEndCol);
  const rangeRef = `${cellA1(s.row, s.col)}:${cellA1(endRow, endCol)}`;
  return quoteSheetRef(sheetName, rangeRef);
}

/**
 * Bug-7397 R12-2: extend a range address downward by `extraRows`.
 *
 * The refresh path uses this to pull the PROVENANCE FOOTER ROW inside the
 * region it locks and rewrites. The footer sits one row below the table body,
 * so a refresh that grows the table writes result data over the footer's old
 * cell, and a refresh that shrinks it leaves the footer stranded below blank
 * rows. Extending the union by one row covers BOTH the footer's current
 * position (current extent + 1) and its intended position (intended extent + 1)
 * -- max(a,b) + 1 == max(a + 1, b + 1) -- so a single extension is exact, not
 * an approximation.
 */
export function expandRangeRows(rangeAddress: string, extraRows: number): string {
  const { sheetName, startCell, endCell } = parseRangeAddress(rangeAddress);
  const s = parseCellRef(startCell);
  const e = parseCellRef(endCell);
  const endRow = Math.max(s.row, e.row) + Math.max(0, extraRows);
  const rangeRef = `${cellA1(Math.min(s.row, e.row), Math.min(s.col, e.col))}:${cellA1(endRow, Math.max(s.col, e.col))}`;
  return quoteSheetRef(sheetName, rangeRef);
}

// ---- Entity usage manifest (Phase 5) ----

declare const OfficeRuntime: {
  storage: {
    getItem(key: string): Promise<string | null>;
    setItem(key: string, value: string): Promise<void>;
    removeItem(key: string): Promise<void>;
  };
};

export interface EntityUsageEntry {
  id: string;
  type: 'named_set' | 'kpi';
  displayName: string;
  certificationStatus?: string;
  updatedAt?: string;
  insertedAt: string;
  cellLocations: string[];
  // The subset of cellLocations whose whole insert is that one cell. A later
  // successful write to such a cell replaces the dependency; the anchors of
  // multi-cell inserts (rows, scorecards, named-set spills) are never listed.
  singleCellLocations?: string[];
  // For each cellLocation that is a scorecard's anchor: the row this KPI holds
  // below the header. A scorecard written over it replaces the rows it covers.
  scorecardRows?: Record<string, number>;
  // F-025-16: the workbook and model the entity was inserted into. The manifest
  // lives in OfficeRuntime.storage, which is per-add-in per-MACHINE — shared
  // across every workbook the user opens. Without these scoping keys, inserting
  // a KPI from model A in workbook 1 raised a spurious "Deleted from server"
  // warning the moment the user switched to model B or opened workbook 2.
  // Entries are now only compared against the model they belong to, in the
  // workbook they were inserted into. Legacy entries (written before this fix)
  // have neither key and are treated as belonging to the current scope so they
  // are not orphaned.
  workbookId?: string;
  modelId?: string;
}

// F-025-16: a stable per-workbook identifier persisted in the workbook's own
// settings (Office.context.document.settings), so it travels with the .xlsx
// file and is distinct per workbook. It keys the workbook's saved scope.
//
// A copy of the file carries the same settings, so the id is bound to the
// document address it was issued for. A document opened at another address (a
// copy, or the file saved under another name) receives its own id and starts
// from the scope and usage records its source saved; the two never share a
// record again. An id saved without an address was issued before ids were
// bound, so copies made since then carry it too: it is not proof of this
// document, and the document receives its own id the same way.
let _workbookIdPromise: Promise<string | null> | null = null;
let _workbookIdAddress = '';
const WORKBOOK_ID_SETTING = 'tessallite_workbook_id';
const WORKBOOK_ADDRESS_SETTING = 'tessallite_workbook_address';

function generateId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `wb_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * Where the document is stored now. Excel keeps `document.url` at the address
 * the document was opened from, also after Save As; only the file properties
 * follow the file. Empty when Office does not say.
 */
function documentAddress(): Promise<string> {
  return new Promise<string>((resolve) => {
    try {
      const document = Office.context.document;
      if (typeof document.getFilePropertiesAsync !== 'function') {
        resolve(document.url || '');
        return;
      }
      document.getFilePropertiesAsync((result) => resolve(
        String(result.status) === 'succeeded' ? result.value?.url || document.url || '' : '',
      ));
    } catch {
      resolve('');
    }
  });
}

/** Save the document settings; resolves false when Office did not save them. */
function saveDocumentSettings(settings: Office.Settings): Promise<boolean> {
  return new Promise<boolean>((resolve) => {
    settings.saveAsync((result) => resolve(String((result as { status?: unknown } | undefined)?.status) === 'succeeded'));
  });
}

async function resolveWorkbookId(address: string): Promise<string | null> {
  try {
    if (typeof Office === 'undefined' || !Office.context?.document?.settings) return null;
    const settings = Office.context.document.settings;
    const existing = (settings.get(WORKBOOK_ID_SETTING) as string | null) || null;
    const boundAddress = (settings.get(WORKBOOK_ADDRESS_SETTING) as string | null) || '';
    if (existing && (!address || boundAddress === address)) return existing;
    const fresh = generateId();
    settings.set(WORKBOOK_ID_SETTING, fresh);
    settings.set(WORKBOOK_ADDRESS_SETTING, address);
    if (!(await saveDocumentSettings(settings))) {
      // An id that is not saved with the document is not this workbook's
      // identity; put the settings back and report no id.
      if (existing) settings.set(WORKBOOK_ID_SETTING, existing);
      else settings.remove(WORKBOOK_ID_SETTING);
      if (boundAddress) settings.set(WORKBOOK_ADDRESS_SETTING, boundAddress);
      else settings.remove(WORKBOOK_ADDRESS_SETTING);
      return null;
    }
    if (existing) {
      try {
        await copyWorkbookScope(existing, fresh);
        await copyManifestEntries(existing, fresh);
      } catch (err) {
        // The id is saved: this document is no longer the source's. It starts
        // without the source's records rather than sharing them.
        console.warn('[tessallite] could not copy the saved scope to the new workbook id:', err);
      }
    }
    return fresh;
  } catch {
    return null;
  }
}

export async function getWorkbookId(): Promise<string | null> {
  const address = await documentAddress();
  if (_workbookIdPromise && (!address || address === _workbookIdAddress)) return _workbookIdPromise;
  _workbookIdAddress = address;
  const pending = resolveWorkbookId(address);
  _workbookIdPromise = pending;
  // A failed read or save is not remembered: the next call tries again.
  void pending.then((id) => {
    if (id === null && _workbookIdPromise === pending) _workbookIdPromise = null;
  });
  return pending;
}

/** Test-only: reset the memoised workbook id between cases. */
export function _resetWorkbookIdCache(): void {
  _workbookIdPromise = null;
  _workbookIdAddress = '';
}

/**
 * F-025-16: an entry belongs to the active scope when its workbook AND model
 * match the current context. Legacy entries with no scope keys (written before
 * this fix) are treated as in-scope so they are not falsely orphaned.
 */
function entryInScope(
  entry: EntityUsageEntry,
  workbookId: string | null,
  modelId: string | null,
): boolean {
  if (entry.workbookId && workbookId && entry.workbookId !== workbookId) return false;
  if (entry.modelId && modelId && entry.modelId !== modelId) return false;
  return true;
}

export interface EntityManifest {
  version: 1;
  entries: EntityUsageEntry[];
}

const MANIFEST_XML_KEY = 'tessallite_entity_manifest';

async function readManifestFromStorage(): Promise<EntityManifest> {
  const empty: EntityManifest = { version: 1, entries: [] };
  try {
    const raw = await OfficeRuntime.storage.getItem(MANIFEST_XML_KEY);
    if (!raw) return empty;
    return JSON.parse(raw) as EntityManifest;
  } catch {
    return empty;
  }
}

async function writeManifestToStorage(manifest: EntityManifest): Promise<void> {
  try {
    await OfficeRuntime.storage.setItem(MANIFEST_XML_KEY, JSON.stringify(manifest));
  } catch {
    // non-critical
  }
}

/** Add one use of an entity to the manifest and return its entry. */
function recordUsage(
  manifest: EntityManifest,
  workbookId: string | null,
  type: 'named_set' | 'kpi',
  entityId: string,
  displayName: string,
  cellAddress: string,
  certificationStatus?: string,
  updatedAt?: string,
  modelId?: string,
  singleCell = false,
): EntityUsageEntry {
  const existing = manifest.entries.find(
    e => e.id === entityId && e.type === type &&
      (e.workbookId ?? workbookId ?? null) === (workbookId ?? null) &&
      (e.modelId ?? modelId ?? null) === (modelId ?? null),
  );
  if (existing) {
    if (!existing.cellLocations.includes(cellAddress)) {
      existing.cellLocations.push(cellAddress);
    }
    const single = (existing.singleCellLocations ?? []).filter(location => location !== cellAddress);
    existing.singleCellLocations = singleCell ? [...single, cellAddress] : single;
    delete existing.scorecardRows?.[cellAddress];
    if (certificationStatus) existing.certificationStatus = certificationStatus;
    if (updatedAt) existing.updatedAt = updatedAt;
    if (workbookId && !existing.workbookId) existing.workbookId = workbookId;
    if (modelId && !existing.modelId) existing.modelId = modelId;
    return existing;
  }
  const entry: EntityUsageEntry = {
    id: entityId,
    type,
    displayName,
    certificationStatus,
    updatedAt,
    insertedAt: new Date().toISOString(),
    cellLocations: [cellAddress],
    singleCellLocations: singleCell ? [cellAddress] : [],
    workbookId: workbookId ?? undefined,
    modelId,
  };
  manifest.entries.push(entry);
  return entry;
}

export async function trackEntityUsage(
  type: 'named_set' | 'kpi',
  entityId: string,
  displayName: string,
  cellAddress: string,
  certificationStatus?: string,
  updatedAt?: string,
  modelId?: string,
  singleCell = false,
): Promise<void> {
  // F-025-16: tag the entry with its workbook + model so later staleness checks
  // only fire when the same model is loaded in the same workbook.
  const workbookId = await getWorkbookId();
  const manifest = await readManifestFromStorage();
  recordUsage(manifest, workbookId, type, entityId, displayName, cellAddress,
    certificationStatus, updatedAt, modelId, singleCell);
  await writeManifestToStorage(manifest);
}

/**
 * Record a scorecard after its write succeeded. The KPIs of an earlier
 * scorecard at the same anchor, of any model, lose that location when the new
 * one covers their row. Rows below a shorter scorecard are still on the sheet
 * and stay recorded, as do uses recorded before the row was kept.
 */
export async function trackScorecardUsage(
  kpis: { id: string; name: string; display_name: string | null; updated_at?: string }[],
  anchorAddress: string,
  modelId?: string,
): Promise<void> {
  const workbookId = await getWorkbookId();
  const manifest = await readManifestFromStorage();
  manifest.entries = manifest.entries.filter(entry => {
    const row = entry.scorecardRows?.[anchorAddress];
    if (row === undefined || row > kpis.length || !entryInScope(entry, workbookId, null)) return true;
    delete entry.scorecardRows![anchorAddress];
    entry.cellLocations = entry.cellLocations.filter(location => location !== anchorAddress);
    return entry.cellLocations.length > 0;
  });
  kpis.forEach((kpi, index) => {
    const entry = recordUsage(manifest, workbookId, 'kpi', kpi.id, kpi.display_name || kpi.name,
      anchorAddress, undefined, kpi.updated_at, modelId);
    entry.scorecardRows = { ...entry.scorecardRows, [anchorAddress]: index + 1 };
  });
  await writeManifestToStorage(manifest);
}

/**
 * Drop the single-cell dependencies a cell held in this workbook. The cell's
 * address belongs to the workbook, so every model's entry is reconciled. Other
 * locations of the same entities stay; an entry with no location left goes.
 */
function releaseCell(manifest: EntityManifest, cellAddress: string, workbookId: string | null): boolean {
  let released = false;
  manifest.entries = manifest.entries.filter(entry => {
    if (!entryInScope(entry, workbookId, null)) return true;
    if (!entry.singleCellLocations?.includes(cellAddress)) return true;
    released = true;
    entry.singleCellLocations = entry.singleCellLocations.filter(location => location !== cellAddress);
    entry.cellLocations = entry.cellLocations.filter(location => location !== cellAddress);
    return entry.cellLocations.length > 0;
  });
  return released;
}

/** Call after a confirmed single-cell write that holds no tracked entity. */
export async function releaseSingleCellDependency(cellAddress: string): Promise<void> {
  const workbookId = await getWorkbookId();
  const manifest = await readManifestFromStorage();
  if (releaseCell(manifest, cellAddress, workbookId)) await writeManifestToStorage(manifest);
}

/** A workbook given its own id keeps the usage records its source made. */
async function copyManifestEntries(fromWorkbookId: string, toWorkbookId: string): Promise<void> {
  const manifest = await readManifestFromStorage();
  const copies = manifest.entries
    .filter(entry => entry.workbookId === fromWorkbookId)
    .map(entry => ({ ...entry, cellLocations: [...entry.cellLocations],
      singleCellLocations: entry.singleCellLocations && [...entry.singleCellLocations],
      scorecardRows: entry.scorecardRows && { ...entry.scorecardRows },
      workbookId: toWorkbookId }));
  if (copies.length === 0) return;
  manifest.entries.push(...copies);
  await writeManifestToStorage(manifest);
}

export async function getEntityManifest(): Promise<EntityManifest> {
  return readManifestFromStorage();
}

export interface StaleEntity {
  entry: EntityUsageEntry;
  currentStatus: string;
  reason: 'deprecated' | 'deleted' | 'status_changed' | 'version_changed';
}

export async function checkStaleEntities(
  currentEntities: { id: string; type: 'named_set' | 'kpi'; certification_status: string; updated_at?: string }[],
  modelId?: string,
): Promise<StaleEntity[]> {
  // F-025-16: only inspect manifest entries that belong to THIS workbook and
  // THIS model. The supplied `currentEntities` are the loaded model's entities,
  // so an entry for a different model/workbook must never be reported "deleted".
  const workbookId = await getWorkbookId();
  const manifest = await readManifestFromStorage();
  const stale: StaleEntity[] = [];

  const lookup = new Map(currentEntities.map(e => [`${e.type}:${e.id}`, e]));

  for (const entry of manifest.entries) {
    if (!entryInScope(entry, workbookId, modelId ?? null)) continue;
    const key = `${entry.type}:${entry.id}`;
    const current = lookup.get(key);

    if (!current) {
      stale.push({ entry, currentStatus: 'deleted', reason: 'deleted' });
    } else if (current.certification_status === 'deprecated' && entry.certificationStatus !== 'deprecated') {
      stale.push({ entry, currentStatus: current.certification_status, reason: 'deprecated' });
    } else if (entry.certificationStatus && current.certification_status !== entry.certificationStatus) {
      stale.push({ entry, currentStatus: current.certification_status, reason: 'status_changed' });
    } else if (entry.updatedAt && current.updated_at && entry.updatedAt !== current.updated_at) {
      stale.push({ entry, currentStatus: current.certification_status, reason: 'version_changed' });
    }
  }

  return stale;
}

export async function updateManifestStatuses(
  currentEntities: { id: string; type: 'named_set' | 'kpi'; certification_status: string; updated_at?: string }[],
  skipUpdatedAtKeys?: Set<string>,
  modelId?: string,
): Promise<void> {
  // F-025-16: only reconcile entries belonging to the active workbook + model.
  const workbookId = await getWorkbookId();
  const manifest = await readManifestFromStorage();
  const lookup = new Map(currentEntities.map(e => [`${e.type}:${e.id}`, e]));

  for (const entry of manifest.entries) {
    if (!entryInScope(entry, workbookId, modelId ?? null)) continue;
    const key = `${entry.type}:${entry.id}`;
    const current = lookup.get(key);
    if (current) {
      entry.certificationStatus = current.certification_status;
      if (current.updated_at && !skipUpdatedAtKeys?.has(key)) {
        entry.updatedAt = current.updated_at;
      }
    }
  }

  await writeManifestToStorage(manifest);
}

export async function removeEntityFromManifest(
  type: 'named_set' | 'kpi',
  entityId: string,
): Promise<void> {
  const manifest = await readManifestFromStorage();
  manifest.entries = manifest.entries.filter(e => !(e.id === entityId && e.type === type));
  await writeManifestToStorage(manifest);
}

/**
 * Bug-7397 R12-4: options for {@link getTableMetadata}.
 */
export interface GetTableMetadataOptions {
  /**
   * Skip the TTL cache and read the workbook. Required by any caller whose
   * correctness depends on the value reflecting the CURRENT host state rather
   * than a value that was true within the last {@link METADATA_CACHE_TTL_MS}
   * -- specifically the refresh path's under-lock re-validation, which exists
   * to answer "did anything change while I was executing the query?". A cached
   * answer to that question compares the original snapshot against itself and
   * can never say "yes". The stale entry for this address is dropped before the
   * read so a discarded result (see the epoch guard in `cacheMetadata`) cannot
   * leave the pre-read value behind for the next caller.
   */
  bypassCache?: boolean;
}

export async function getTableMetadata(
  rangeAddress: string,
  options?: GetTableMetadataOptions,
): Promise<Partial<TableMetadata>> {
  const metadata: Partial<TableMetadata> = {};
  let hostRecord = null as { key: string; data: Record<string, string> } | null;
  // Bug-7397 F-1 (round-3 follow-up): capture the invalidation epoch BEFORE
  // starting the read. If a write invalidates the cache while this read's own
  // Excel.run round trip is still in flight, this read's result is stale by
  // construction and cacheMetadata below must refuse to write it in.
  const epochAtReadStart = _metadataCacheEpoch;
  try {
    await Excel.run(async (context) => {
      // The table under this address is found in the workbook as it is now;
      // its record is found by the table's id (see tableRecordKey).
      const table = await findTableAt(context, rangeAddress);
      if (!table) return;
      const recordKey = tableRecordKey(table.id);
      let record: Record<string, string>;
      const cached = _metadataCache.get(recordKey);
      if (cached && !options?.bypassCache && (Date.now() - cached.ts) < METADATA_CACHE_TTL_MS) {
        record = { ...cached.data };
      } else {
        // Bug-7397 fix #8 / R12-4: an expired or bypassed entry is dropped
        // before the read, so a discarded result (see the epoch guard in
        // cacheMetadata) cannot leave the pre-read value behind.
        _metadataCache.delete(recordKey);
        const namedItems = context.workbook.names;
        namedItems.load('items/name, items/comment');
        await context.sync();
        record = readTableRecord(namedItems.items, recordKey, table.id);
        if (Object.keys(record).length === 0) {
          record = await readLegacyTableRecord(context, namedItems.items, table);
        }
        hostRecord = { key: recordKey, data: record };
      }
      Object.assign(metadata, record);
      // The table's CURRENT top-left cell, never cached: cellContext maps the
      // selected cell to a column from it, and it moves when a column is
      // inserted before the table. Synthetic; setTableMetadata never persists
      // an `_`-prefixed key.
      if (Object.keys(record).length > 0 && !record._legacyRecordUnproven) {
        (metadata as Record<string, string>)['_tableStart'] = table.startCell;
      }
    });
  } catch (err) {
    // Bug-8424: a transient host error is not "no provenance". Return a
    // sentinel WITHOUT caching, so the next read retries and the caller can
    // say what happened.
    console.warn('getTableMetadata failed for', rangeAddress, err);
    return { _metadataFetchFailed: true };
  }
  if (hostRecord) cacheMetadata(hostRecord.key, hostRecord.data, epochAtReadStart);
  return metadata;
}

/**
 * Read one table's record from the workbook's named items: every entry under
 * the table's record key, chunked values reassembled (Bug-7397). An empty
 * record when the stored table id is missing or names another table.
 */
function readTableRecord(
  items: { name: string; comment: string }[],
  recordKey: string,
  tableId: string,
): Record<string, string> {
  const prefix = `${METADATA_PREFIX}${recordKey}_`;
  const raw: Record<string, string> = {};
  let storedTableId: string | null = null;
  for (const item of items) {
    if (!item.name.startsWith(prefix) || !item.comment) continue;
    const eqIdx = item.comment.indexOf('=');
    if (eqIdx <= 0) continue;
    const key = item.comment.slice(0, eqIdx);
    const value = item.comment.slice(eqIdx + 1);
    if (key === TABLE_ID_SUFFIX) storedTableId = value;
    else raw[key] = value;
  }
  if (storedTableId !== tableId) return {};
  return reassembleChunkedMetadata(raw);
}

/**
 * Records written before records were keyed by the Excel table's id are keyed
 * by the hashed sheet name and start cell, `<sheetHash>_<startCell>`, and carry
 * a `__table_range` item. Their named items refer to the table's range as it
 * was written, and Excel moves that reference with the cells when the sheet is
 * renamed or the table moves.
 */
const LEGACY_RANGE_MARKER = '__table_range';
const LEGACY_RECORD_KEY = /^s[0-9a-z]+_[A-Z]{1,3}\d+$/;

function normaliseReference(reference: string): string {
  return reference.replace(/^=/, '').replace(/\$/g, '').toLowerCase();
}

/** The live references of every earlier-format record, by record key. */
async function loadLegacyReferences(
  context: Excel.RequestContext,
  items: { name: string }[],
): Promise<Map<string, string>> {
  const markers = items
    .map(item => item.name)
    .filter(name => name.startsWith(METADATA_PREFIX) && name.endsWith(LEGACY_RANGE_MARKER))
    .map(name => ({ name, key: name.slice(METADATA_PREFIX.length, -LEGACY_RANGE_MARKER.length) }))
    .filter(marker => LEGACY_RECORD_KEY.test(marker.key));
  const references = new Map<string, string>();
  if (markers.length === 0) return references;
  const loaded = markers.map(marker => {
    const item = context.workbook.names.getItem(marker.name);
    item.load('formula');
    return { key: marker.key, item };
  });
  await context.sync();
  for (const { key, item } of loaded) {
    const formula = typeof item.formula === 'string' ? item.formula : '';
    if (formula && !formula.includes('#REF!')) references.set(key, normaliseReference(formula));
  }
  return references;
}

function readLegacyRecordEntries(items: { name: string; comment: string }[], key: string): Record<string, string> {
  const prefix = `${METADATA_PREFIX}${key}_`;
  const raw: Record<string, string> = {};
  for (const item of items) {
    if (!item.name.startsWith(prefix) || !item.comment) continue;
    const eqIdx = item.comment.indexOf('=');
    if (eqIdx <= 0) continue;
    const entryKey = item.comment.slice(0, eqIdx);
    if (entryKey !== LEGACY_RANGE_MARKER) raw[entryKey] = item.comment.slice(eqIdx + 1);
  }
  return reassembleChunkedMetadata(raw);
}

/** The sheet and top-left cell of a normalised reference, e.g. "sheet1!a1". */
function referenceAnchor(reference: string): string {
  return reference.split(':')[0];
}

/**
 * The earlier-format record of `table`, when it is proved to be this table's.
 * Candidates are the records whose reference starts at the table's top-left
 * cell: the reference keeps the extent the table had when it was written, and
 * a table resized since then still starts there. A candidate is proved when it
 * is the only one whose stored column headers are the table's headers now. A
 * candidate that fails this could belong to a table since replaced at that
 * cell: it is reported (`_legacyRecordUnproven`) and never used.
 */
async function readLegacyTableRecord(
  context: Excel.RequestContext,
  items: { name: string; comment: string }[],
  table: LiveTable,
): Promise<Record<string, string>> {
  const references = await loadLegacyReferences(context, items);
  const anchor = referenceAnchor(normaliseReference(table.address));
  const keys = [...references].filter(([, reference]) => referenceAnchor(reference) === anchor).map(([key]) => key);
  if (keys.length === 0) return {};
  const header = context.workbook.tables.getItem(table.id).getHeaderRowRange();
  header.load('values');
  await context.sync();
  const liveHeaders = (header.values[0] ?? []).map(value => String(value));
  const proven = keys
    .map(key => readLegacyRecordEntries(items, key))
    .filter(record => {
      try {
        const stored: unknown = record.columnHeaders ? JSON.parse(record.columnHeaders) : null;
        return Array.isArray(stored) && stored.length === liveHeaders.length
          && stored.every((name, i) => String(name) === liveHeaders[i]);
      } catch {
        return false;
      }
    });
  if (proven.length === 1) return proven[0];
  return { _legacyRecordUnproven: 'true' };
}

/**
 * Remove the earlier-format records anchored at `table`'s top-left cell, once
 * the table's record has been written under its id. Called under the table's
 * block locks; repeating it after a failure is harmless.
 */
async function removeLegacyTableRecords(
  context: Excel.RequestContext,
  table: LiveTable,
): Promise<void> {
  const names = context.workbook.names;
  names.load('items/name');
  await context.sync();
  const references = await loadLegacyReferences(context, names.items);
  const anchor = referenceAnchor(normaliseReference(table.address));
  const keys = [...references].filter(([, reference]) => referenceAnchor(reference) === anchor).map(([key]) => key);
  if (keys.length === 0) return;
  for (const item of names.items) {
    if (keys.some(key => item.name.startsWith(`${METADATA_PREFIX}${key}_`))) {
      context.workbook.names.getItemOrNullObject(item.name).delete();
    }
  }
  await context.sync();
}
