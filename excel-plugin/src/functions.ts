import { kpiWorksheetOutcome } from './utils/kpiValue';
/**
 * Tessallite custom Excel functions.
 *
 * F-025-02: there is exactly ONE published custom-functions namespace,
 * `TESSALLITE`, defined by the `Functions.Namespace` resource in every shipped
 * manifest (`manifest.xml`, `manifest.xml.template`, `sideload-catalog`, and
 * the pane-generated manifest). Office derives the workbook prefix solely from
 * that manifest string; `CustomFunctions.associate('<ID>', fn)` binds the ID,
 * not a second namespace. A separate `TESS.*` namespace was never registered,
 * so `=TESS.KPIVALUE(...)` would resolve to `#NAME?`. All functions below are
 * therefore reachable ONLY under `TESSALLITE.*`; do not reintroduce a `TESS.*`
 * promise in code, metadata, or tests without also publishing (and verifying
 * on a perpetual host) a second manifest namespace.
 *
 * Name-based functions:
 *   TESSALLITE.VALUE(model, measure, [filterCol, filterVal]...)
 *   TESSALLITE.KPI(model, kpiTechnicalName, property)
 *   TESSALLITE.MEMBERVALUE(model, measure, dimension, member, [matchNull])
 *   TESSALLITE.LISTVALUE(model, measure, [filterCol, listMember]...)
 *   TESSALLITE.LISTMEMBERVALUE(model, measure, dimension, listMember)
 *
 * ID-based functions (retained for backward compatibility, same namespace):
 *   TESSALLITE.LISTBYID, TESSALLITE.KPIVALUE, TESSALLITE.KPIGOAL,
 *   TESSALLITE.KPISTATUS
 */

import { classifyFailure } from './utils/serviceFailure';
import {
  listWarningMessage, listLimitMessage, formulaText, missingKpiProperty,
  CELL_MESSAGES, GENERIC_CELL_ERROR, isSafeCellMessage, localizeCellMessage,
} from './utils/cellMessages';
import { rowSecurityDeniedAll } from './utils/rowSecurity';
import { getFunctionRuntimeContext, restoreFunctionContext, bumpCacheGeneration, setCfHeartbeat } from './utils/storage';
import { FunctionBatcher, MeasureRefusal, computeResultKey, type BatchExecutor, type FormulaMember, type FormulaFilter } from './utils/functionBatcher';
import { kpiFormulaNumber, unsafeMeasureCell, unsafeWholeNumber } from './utils/measureValues';
import { excelDateType, fromExcelDateSerial } from './utils/excelDates';
import { decodeSqlListCell, sqlListCell } from './utils/excelFormulas';
import { withTimeout } from './utils/withTimeout';

// ---------------------------------------------------------------------------
// Shared infrastructure
// ---------------------------------------------------------------------------

/**
 * Bug-9749: wall-clock ceiling for ONE request issued by the custom-functions
 * runtime.
 *
 * A network can stall a request indefinitely and `fetch()` has NO default timeout, so without a ceiling the returned promise
 * never settles and the cell is stuck at `#GETTING_DATA` forever.
 *
 * This is the same class of defect Bug-6914 hardened `FunctionBatcher` against
 * ("an unsettled promise is a cell stuck at #GETTING_DATA forever"), but the
 * batcher can only settle the promises it OWNS: it awaits `this.execute`, and
 * when that await never returns the batcher has nothing to settle. The ceiling
 * therefore has to live here, at the one unbounded await in the chain.
 */
const REQUEST_TIMEOUT_MS = 30_000;
/**
 * A formula can start the add-in, so it waits for the workbook's session to be
 * restored: just longer than `startupRead` can take. After that the cell
 * reports an error instead of staying at #GETTING_DATA (Bug-10184).
 */
const CONTEXT_READ_TIMEOUT_MS = 25_000;

/**
 * Apply the request ceiling, converting the raw `timeout_<ms>ms` marker into a
 * user-readable, allow-listed cell message and cancelling the in-flight request
 * so the socket is not leaked.
 */
async function withRequestTimeout<T>(promise: Promise<T>, onTimeout: () => void): Promise<T> {
  try {
    return await withTimeout(promise, REQUEST_TIMEOUT_MS);
  } catch (e) {
    if (e instanceof Error && e.message.startsWith('timeout_')) {
      onTimeout();
      throw new Error(CELL_MESSAGES.requestTimedOut);
    }
    throw e;
  }
}

interface ResolvedRequestContext {
  jwt: string;
  serverUrl: string;
}

const executePath = '/api/v1/plugin/execute';

async function apiRequest<T>(
  path: string,
  method = 'GET',
  body?: unknown,
  resolvedContext?: ResolvedRequestContext,
): Promise<T> {
  let requestContext = resolvedContext;
  if (!requestContext) {
    const storedContext = await getFunctionRuntimeContext();
    if (!storedContext.jwt) throw new Error(CELL_MESSAGES.notSignedIn);
    if (!storedContext.profile) throw new Error(CELL_MESSAGES.noProfile);
    requestContext = {
      jwt: storedContext.jwt,
      serverUrl: storedContext.profile.serverUrl,
    };
  }

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${requestContext.jwt}`,
  };

  // Bug-9749: `AbortController` lets the timeout actually cancel the request.
  // An older engine may lack it, so degrade to a plain race rather
  // than throwing when the constructor is absent — a missing API must never
  // break every request.
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const init: RequestInit = {
    method,
    headers,
    credentials: 'omit',
    body: body ? JSON.stringify(body) : undefined,
  };
  if (controller) init.signal = controller.signal;

  const res = await withRequestTimeout(
    fetch(`${requestContext.serverUrl.replace(/\/$/, '')}${path}`, init),
    () => controller?.abort(),
  );

  if (!res.ok) {
    let failure: unknown;
    try {
      failure = await withTimeout(res.json(), REQUEST_TIMEOUT_MS);
    } catch {
      // Empty, invalid or unreadable bodies still have an HTTP status.
    }
    // Metadata failures affect the whole request, even for numeric filters
    // resolved inside the batch executor.
    const Refusal = path === executePath && (res.status === 403 || res.status === 422)
      ? MeasureRefusal : Error;
    switch (classifyFailure(res.status, failure)) {
      case 'badRequest': throw new Error(CELL_MESSAGES.badRequest);
      case 'timeout': throw new Error(CELL_MESSAGES.requestTimedOut);
      case 'large': throw new Error(CELL_MESSAGES.tooLarge);
      case 'limit': throw new Error(CELL_MESSAGES.rateLimited);
      case 'source': throw new Error(CELL_MESSAGES.sourceError);
      case 'busy': throw new Error(CELL_MESSAGES.unavailable);
      case 'session': throw new Error(CELL_MESSAGES.sessionExpired);
      case 'denied': throw new Refusal(CELL_MESSAGES.accessDenied);
      case 'missing': throw new Error(CELL_MESSAGES.notFound);
      case 'deploy': throw new Error(CELL_MESSAGES.publishedModelUnavailable);
      case 'server': throw new Error(CELL_MESSAGES.serverError);
      case 'rowSecurity': throw new Error(CELL_MESSAGES.rowSecurity);
      case 'combination': throw new Refusal(CELL_MESSAGES.combination);
      case 'invalid': {
        const detail = failure && typeof failure === 'object' && 'detail' in failure ? failure.detail : null;
        // Binding errors can carry a typed detail. Validation arrays and
        // unreadable responses give no evidence of a measure refusal.
        const message = detail && typeof detail === 'object' && 'message' in detail ? detail.message : detail;
        if (typeof message !== 'string' || !message) throw new Error(CELL_MESSAGES.invalid);
        if (message.startsWith('Time-comparison measure')) throw new Refusal(CELL_MESSAGES.dateRequired);
        if (message.startsWith('Unknown column')) throw new Refusal(CELL_MESSAGES.unknownField);
        throw new Refusal(CELL_MESSAGES.invalid);
      }
      default: throw new Error(CELL_MESSAGES.requestFailed);
    }
  }

  // Bug-9749: headers can arrive while the body never does; the ceiling covers
  // the body read too, so no path through this function can hang forever.
  const value = await withRequestTimeout(res.json() as Promise<T>, () => controller?.abort());
  if ('modelId' in requestContext) {
    await assertContextCurrent(requestContext as FullContext);
  }
  return value;
}

async function withContextTimeout<T>(read: Promise<T>): Promise<T> {
  try {
    return await withTimeout(read, CONTEXT_READ_TIMEOUT_MS);
  } catch (e) {
    if (e instanceof Error && e.message.startsWith('timeout_')) {
      throw new Error(CELL_MESSAGES.contextUnavailable);
    }
    throw e;
  }
}

async function assertContextCurrent(ctx: FullContext): Promise<void> {
  const current = await withContextTimeout(getFunctionRuntimeContext());
  if (current.profile?.id !== ctx.profileId || current.profile?.serverUrl !== ctx.serverUrl || current.jwt !== ctx.jwt
    || current.modelContext?.projectId !== ctx.projectId || current.modelContext?.modelId !== ctx.modelId
    || current.personaId !== ctx.personaId || (current.factGroupId ?? null) !== ctx.factGroupId
    || (current.deployedVersionId ?? null) !== ctx.deployedVersionId || current.generation !== ctx.generation
    || current.dateAnchor !== ctx.dateAnchor) {
    throw new Error(CELL_MESSAGES.batcherInvalidated);
  }
}

/**
 * Query string for a CONSUMPTION read from a custom function
 * (Bug-8710 / Bug-8712).
 *
 * Formulas do not go through `api/modelService.ts`. They are a SECOND client of
 * the same routes and need `deployed_only` in their own right. Same authority:
 * the deployed snapshot is the contract, the live state is editor-only
 * (F-013-01).
 */
function consumptionQuery(personaId?: string | null, factGroupId?: string | null): string {
  const params = new URLSearchParams({ deployed_only: 'true' });
  if (personaId) params.set('persona_id', personaId);
  if (factGroupId) params.set('fact_group_id', factGroupId);
  return `?${params.toString()}`;
}

type KpiEvalResult = import('./types/tessallite').KpiEvaluateWireResponse;

type PreviewResult = import('./types/tessallite').NamedSetPreviewResponse;

const kpiCache = new Map<string, { data: KpiEvalResult; ts: number }>();
const listCache = new Map<string, { data: string[][]; ts: number }>();
/** F11: cached KPI list for TESSALLITE.KPI name lookups. */
const kpiListCache = new Map<string, { data: { id: string; name: string; display_name: string }[]; ts: number }>();
const kpiListInFlight = new Map<string, Promise<{ id: string; name: string; display_name: string }[]>>();
const kpiEvaluationInFlight = new Map<string, Promise<KpiEvalResult>>();
const CACHE_TTL_MS = 60_000;

/**
 * Clear the local TTL caches and batcher of THIS runtime synchronously.
 * Does not start a new generation; `clearFunctionCaches` does both.
 */
function clearLocalFunctionCaches(): void {
  kpiCache.clear();
  listCache.clear();
  kpiListCache.clear();
  kpiListInFlight.clear();
  kpiEvaluationInFlight.clear();
  contextReadEpoch += 1;
  contextReadInFlight = null;
  valueBatcher.invalidate();
}

/**
 * Clear all custom function caches, invalidate the batcher and start a new
 * cache generation, so no formula already running can return an old value.
 */
export function clearFunctionCaches(): void {
  clearLocalFunctionCaches();
  bumpCacheGeneration();
}

/**
 * Recalculate every cell of the pane's own workbook so each existing
 * TESSALLITE.* cell re-evaluates against the freshly invalidated caches.
 * Resolves when the recalc request has been submitted. Failure is required
 * caller-visible state; invalidating a cache alone does not refresh values
 * already on the worksheet.
 *
 * Only this workbook: `application.calculate` recalculates every open
 * workbook, and a change of scope here concerns no other workbook.
 */
function requestFullWorkbookRecalc(isCurrent: () => boolean = () => true): Promise<void> {
  if (!isCurrent()) return Promise.resolve();
  if (typeof Excel === 'undefined') return Promise.reject(new Error(CELL_MESSAGES.recalcUnavailable));
  return Promise.resolve().then(() => Excel.run(async (context) => {
      if (!isCurrent()) return;
      const sheets = context.workbook.worksheets;
      sheets.load('items/name');
      await context.sync();
      if (!isCurrent()) return;
      for (const sheet of sheets.items) sheet.calculate(true);
      await context.sync();
    }));
}

/**
 * F-025-03: single awaited context-transition operation for persona/profile/
 * model switches. `persist` commits the new governed scope first. This
 * function then, in order:
 *   1. clears the local caches,
 *   2. starts a new cache generation, and
 *   3. recalculates every cell of this workbook so already-inserted cells
 *      recompute under the new scope instead of retaining the previous
 *      persona's values.
 */
export interface ContextTransitionOptions {
  /** The task-pane generation that owns this transition, when applicable. */
  generation?: number;
  /** False once a newer project/model transition supersedes this one. */
  isCurrent?: () => boolean;
  /** Persist the new governed scope before invalidating any cache. */
  persist?: () => Promise<void>;
}

let contextTransitionQueue: Promise<void> = Promise.resolve();

export function applyContextTransition(
  options: ContextTransitionOptions = {},
): Promise<void> {
  const isCurrent = options.isCurrent ?? (() => true);
  const transition = contextTransitionQueue.then(async () => {
    if (!isCurrent()) return;
    if (options.persist) {
      await options.persist();
      if (!isCurrent()) return;
    }
    if (!isCurrent()) return;
    clearLocalFunctionCaches();
    if (!isCurrent()) return;
    bumpCacheGeneration(options.generation);
    await requestFullWorkbookRecalc(isCurrent);
  });
  contextTransitionQueue = transition.then(
    () => undefined,
    () => undefined,
  );
  return transition;
}

/**
 * Refresh values: invalidate caches and recalculate every TESSALLITE.* cell
 * of this workbook. Called by the taskpane's "Refresh values" button.
 * Now awaitable so the caller can sequence UI feedback.
 */
export async function refreshCustomFunctionValues(): Promise<void> {
  await applyContextTransition();
}

interface FullContext extends ResolvedRequestContext {
  profileId: string;
  projectId: string;
  modelId: string;
  modelSlug?: string;
  modelName?: string;
  personaId: string | null;
  factGroupId: string | null;
  dateAnchor?: number;
  deployedVersionId: string | null;
  generation: string | null;
}

/**
 * Bug-6912: the cache generation the caches were filled under. When the
 * pane has started a newer one, clear them before serving anything.
 */
let lastSeenGeneration: string | null = null;
let contextReadEpoch = 0;
let contextReadInFlight: { epoch: number; promise: Promise<FullContext> } | null = null;
/** Bug-6912: exported for testing. Resets the last-seen state. */
export function _resetLastSeenGeneration(): void {
  lastSeenGeneration = null;
  contextReadEpoch += 1;
  contextReadInFlight = null;
}

async function loadFullContext(epoch: number): Promise<FullContext> {
  const stored = await getFunctionRuntimeContext();
  const { profile, modelContext: ctx, jwt, personaId, factGroupId, deployedVersionId, generation } = stored;
  if (!profile) throw new Error(CELL_MESSAGES.noProfile);
  if (!ctx) throw new Error(CELL_MESSAGES.noModelSelected);
  if (!jwt) throw new Error(CELL_MESSAGES.notSignedIn);
  if (epoch !== contextReadEpoch) throw new Error(CELL_MESSAGES.batcherInvalidated);

  // Bug-6912: Refresh, a persona or profile switch and sign-out start a new
  // generation.
  // Clear only TTL caches. Queued calls validate their own scope, so a
  // generation change must not cancel fresh calls alongside stale ones.
  if (generation !== lastSeenGeneration) {
    kpiCache.clear();
    listCache.clear();
    kpiListCache.clear();
    kpiListInFlight.clear();
    kpiEvaluationInFlight.clear();
    lastSeenGeneration = generation;
  }

  // A formula is running, so the pane's binding check can pass.
  setCfHeartbeat();

  return {
    profileId: profile.id,
    serverUrl: profile.serverUrl,
    jwt,
    ...ctx,
    dateAnchor: stored.dateAnchor,
    personaId: personaId ?? null,
    factGroupId: factGroupId ?? null,
    deployedVersionId: deployedVersionId ?? null,
    generation,
  };
}

async function requireFullContext(): Promise<FullContext> {
  // Bug-10184: all formulas started by one insertion/recalculation share one
  // context read. A timeout clears the slot so a later recalc can retry.
  if (!contextReadInFlight) {
    const epoch = contextReadEpoch;
    contextReadInFlight = { epoch, promise: loadFullContext(epoch) };
  }
  const current = contextReadInFlight;
  try {
    return await withContextTimeout(current.promise);
  } finally {
    if (contextReadInFlight === current) contextReadInFlight = null;
  }
}

function normaliseModelKey(value: string): string {
  return value.trim().toLowerCase();
}

function assertFormulaModelMatchesActiveContext(formulaModel: string, ctx: FullContext): void {
  const requested = normaliseModelKey(formulaModel);
  const accepted = [ctx.modelSlug, ctx.modelName, ctx.modelId]
    .filter((value): value is string => Boolean(value))
    .map(normaliseModelKey);
  if (!accepted.includes(requested)) {
    throw new Error(CELL_MESSAGES.formulaModelMismatch);
  }
}

function contextKeyPrefix(ctx: FullContext): string {
  return JSON.stringify([ctx.profileId, ctx.serverUrl, ctx.jwt, ctx.projectId, ctx.modelId,
    ctx.personaId, ctx.factGroupId, ctx.deployedVersionId]) + ':';
}

function cacheKey(ctx: FullContext, entityId: string): string {
  return `${contextKeyPrefix(ctx)}${entityId}`;
}

/**
 * F-025-13: drop every cached entry that does not belong to the active context
 * before any cache hit can be returned. The Maps belong to
 * this workbook only.
 */
function purgeForeignProfileEntries(ctx: FullContext): void {
  const prefix = contextKeyPrefix(ctx);
  for (const key of kpiCache.keys()) {
    if (!key.startsWith(prefix)) kpiCache.delete(key);
  }
  for (const key of listCache.keys()) {
    if (!key.startsWith(prefix)) listCache.delete(key);
  }
  for (const key of kpiListCache.keys()) {
    if (!key.startsWith(prefix)) kpiListCache.delete(key);
  }
}

/**
 * F11: cached KPI list for TESSALLITE.KPI name lookups. Uses the shared
 * kpiListCache so repeated evaluations within the TTL do not refetch.
 * Invalidated by clearFunctionCaches() (Refresh action).
 */
async function getKpiListCached(ctx: FullContext): Promise<{ id: string; name: string; display_name: string }[]> {
  const key = cacheKey(ctx, '_kpi_list');
  const cached = kpiListCache.get(key);
  if (cached && Date.now() - cached.ts < CACHE_TTL_MS) return cached.data;
  const existing = kpiListInFlight.get(key);
  if (existing) return existing;

  const startEpoch = contextReadEpoch;

  const request = apiRequest<{ id: string; name: string; display_name: string }[]>(
    `/api/v1/projects/${ctx.projectId}/models/${ctx.modelId}/kpis${consumptionQuery(ctx.personaId, ctx.factGroupId)}`,
    'GET',
    undefined,
    ctx,
  ).then((data) => {
    if (contextReadEpoch === startEpoch) {
      kpiListCache.set(key, { data, ts: Date.now() });
    }
    return data;
  }).finally(() => {
    if (kpiListInFlight.get(key) === request) {
      kpiListInFlight.delete(key);
    }
  });
  kpiListInFlight.set(key, request);
  return request;
}

/**
 * The one line a failed cell gets to say.
 *
 * Bug-9910. This used to match the message against a hand-maintained list of
 * safe prefixes, and everything unmatched became the generic "check the panel"
 * text — which the panel does not elaborate on either. The list was not
 * extended five times running (Bug-8712, Bug-9749, Bug-9759, Bug-9880,
 * Bug-9910), and each miss was found live as an unexplained cell, so the
 * membership test no longer guesses from the text.
 *
 * Only authored messages can reach a worksheet.
 */
function safeErrorMessage(e: unknown): string {
  const msg = (e instanceof Error) ? e.message : 'Unknown error';
  return isSafeCellMessage(msg) ? msg : GENERIC_CELL_ERROR;
}

function formulaFailure(error: unknown, model?: string, measure?: string): string {
  if (typeof CustomFunctions !== 'undefined' && CustomFunctions.Error && error instanceof CustomFunctions.Error) {
    throw error;
  }
  const message = safeErrorMessage(error);
  const signIn = message === CELL_MESSAGES.sessionExpired || message === CELL_MESSAGES.notSignedIn;
  // Identify only the caller's own formula, even for a shared batch refusal.
  const context = message === CELL_MESSAGES.unknownField && model && measure ? ` (${model} / ${measure})` : '';
  return makeFunctionError(signIn ? 'connect' : 'invalidValue', localizeCellMessage(message) + context);
}

/**
 * F6: Build an error value for a custom function cell.
 *
 * On desktop Excel with CustomFunctions.ErrorCode available, this THROWS a
 * CustomFunctions.Error which Excel catches and renders as a cell error
 * indicator (#N/A, #VALUE!) with the message in the tooltip. The caller
 * must NOT wrap this call in a try/catch that would swallow the CF Error.
 *
 * On hosts without CF Error support (web, tests), returns an error string
 * that Excel renders as the cell text.
 *
 * `code` maps to:
 *   'connect'      -> #N/A + "#CONNECT!" prefix (auth issues)
 *   'notAvailable' -> #N/A (no data)
 *   'invalidValue' -> #VALUE! (bad args)
 *
 * Unit-testable: in the test environment CustomFunctions.Error/ErrorCode are
 * not defined, so the fallback string is returned. Live CF Error rendering
 * goes on the manual checklist.
 */
export function makeFunctionError(
  code: 'connect' | 'notAvailable' | 'invalidValue',
  message: string,
): never | string {
  const error = functionErrorValue(code, message);
  if (typeof error === 'string') return error;
  throw error;
}

// Streaming functions publish errors with setResult instead of throwing.
function functionErrorValue(
  code: 'connect' | 'notAvailable' | 'invalidValue',
  message: string,
): CustomFunctions.Error | string {
  if (typeof CustomFunctions !== 'undefined' && CustomFunctions.ErrorCode && CustomFunctions.Error) {
    const errorCode = code === 'invalidValue'
      ? CustomFunctions.ErrorCode.invalidValue
      : CustomFunctions.ErrorCode.notAvailable;
    return new CustomFunctions.Error(errorCode, message);
  }
  // Fallback: return a string that Excel renders as the cell value.
  const prefixMap: Record<string, string> = {
    connect: '#CONNECT!',
    notAvailable: '#N/A',
    invalidValue: '#ERROR:',
  };
  return `${prefixMap[code] || '#ERROR:'} ${message}`;
}

// ---------------------------------------------------------------------------
// Phase A: Coalescing batcher for TESSALLITE.VALUE / TESSALLITE.MEMBERVALUE
// ---------------------------------------------------------------------------

/**
 * The batch executor: issues one plugin-protocol query per (model, filter-shape)
 * group and returns a map of resultKey -> value.
 *
 * Uses the correct /api/v1/plugin/execute contract:
 *   POST body: { project_id, model_id, measures, dimensions, filters, persona_id }
 *   where filters is an array of { dimension, operator, values }.
 *
 * WRONG-NUMBERS GUARD: when `dimensionColumns` is non-empty, those columns
 * are included as dimensions (GROUP BY) in the query. The response returns
 * one row per member-value tuple. Each invocation's promise receives its own
 * row's value — never another member's number. A member absent from the
 * grouped result is retried with the original scalar filters.
 */
async function batchExecute(
  ctx: FullContext,
  model: string,
  measures: string[],
  singleValueFilters: FormulaFilter[],
  dimensionColumns: string[],
  filterValueSets: Map<string, Set<FormulaMember>>,
): ReturnType<BatchExecutor> {
  assertFormulaModelMatchesActiveContext(model, ctx);

  // The query's dimensions = the GROUP BY columns (multi-value filter
  // columns that become dimension axes in the result).
  const allDimensions = [...dimensionColumns];

  const numeric = singleValueFilters.some(([, v]) => typeof v === 'number')
    || dimensionColumns.some(col => typeof filterValueSets.get(col)?.values().next().value === 'number');
  const dimensions = numeric ? await apiRequest<{ name: string; data_type: string }[]>(
    `/api/v1/projects/${ctx.projectId}/models/${ctx.modelId}/dimensions${consumptionQuery(ctx.personaId, ctx.factGroupId)}`,
    'GET', undefined, ctx,
  ) : [];
  function operand(column: string, value: FormulaMember): number | string {
    if (value === null) throw new Error(CELL_MESSAGES.unknownDimension);
    if (typeof value === 'string') return value;
    const dimension = dimensions.find(d => d.name === column);
    if (!dimension) throw new Error(CELL_MESSAGES.unknownDimension);
    const type = excelDateType(dimension.data_type);
    if (!type) return value;
    const date = ctx.dateAnchor === undefined ? undefined : fromExcelDateSerial(value, type, ctx.dateAnchor);
    if (!date) throw new Error(CELL_MESSAGES.invalidDate);
    return date;
  }
  const queryFilters = singleValueFilters.map(([dimension, value]) => value === null
    ? { dimension, operator: 'is_null' }
    : { dimension, operator: 'eq', values: [operand(dimension, value)] });
  const requested = new Map<string, Map<string, FormulaMember>>();
  for (const dimension of dimensionColumns) {
    const originals = new Map<string, FormulaMember>();
    const values: (string | number)[] = [];
    for (const member of filterValueSets.get(dimension)!) {
      let value: string | number;
      try {
        value = operand(dimension, member);
      } catch (error) {
        // An invalid date in one cell must not poison a valid sibling.
        // Missing keys retry as exact tuples, where that cell gets its error.
        if (error instanceof Error && error.message === CELL_MESSAGES.invalidDate) continue;
        throw error;
      }
      originals.set(String(value), member);
      values.push(value);
    }
    if (!values.length) throw new Error(CELL_MESSAGES.invalidDate);
    requested.set(dimension, originals);
    queryFilters.push({ dimension, operator: 'in', values });
  }

  const body: Record<string, unknown> = {
    project_id: ctx.projectId,
    model_id: ctx.modelId,
    measures,
    dimensions: allDimensions.length > 0 ? allDimensions : undefined,
    filters: queryFilters.length > 0 ? queryFilters : undefined,
    persona_id: ctx.personaId || undefined,
    ...(ctx.factGroupId ? { fact_group_id: ctx.factGroupId } : {}),
  };

  const result = await apiRequest<import('./types/tessallite').ExecuteResponse>(
    executePath,
    'POST',
    body,
    ctx,
  );

  // Bug-8453 / R3 finding S-1 [worst-case wrong number]. A row-security
  // deny-all returns HTTP 200. For a COUNT/COALESCE-shaped measure it returns a
  // row containing 0, which would land a fabricated business figure in a
  // spreadsheet cell that the user then formats, charts and forwards. Throwing
  // puts every cell in this batch into an Excel error state with a readable
  // message instead — the same convention the auth and transport failures above
  // use. Branch on the sentinel, never on data.length.
  if (rowSecurityDeniedAll(result)) {
    throw new Error(CELL_MESSAGES.rowSecurityDenyAll);
  }

  const values = new Map<string, number | string | null | Error>();
  const complete = result.complete !== false;
  if (!result.data?.length) return { values, complete };

  const cellValue = (index: number, measure: string) => {
    const value = result.data[index][measure];
    if (unsafeMeasureCell(result, index, measure)) return new Error(CELL_MESSAGES.precisionLoss);
    if (value == null || value === '') return null;
    return typeof value === 'number' ? value : String(value);
  };

  if (dimensionColumns.length === 0) {
    for (const measure of measures) {
      values.set(computeResultKey(measure, singleValueFilters), cellValue(0, measure));
    }
    return { values, complete };
  }

  const ambiguousKeys = new Set<string>();
  for (const [index, row] of result.data.entries()) {
    const groupedFilters: FormulaFilter[] = [];
    for (const column of dimensionColumns) {
      const member = row[column];
      if (typeof member !== 'string' && typeof member !== 'number' && typeof member !== 'boolean') break;
      const original = requested.get(column)?.get(String(member));
      if (original === undefined) break;
      groupedFilters.push([column, original]);
    }
    if (groupedFilters.length !== dimensionColumns.length) continue;

    const rowFilters = [...singleValueFilters, ...groupedFilters];
    for (const measure of measures) {
      const key = computeResultKey(measure, rowFilters);
      if (ambiguousKeys.has(key)) continue;
      if (values.has(key)) {
        // A duplicated response key cannot identify one grouped row.
        ambiguousKeys.add(key);
        values.delete(key);
      } else {
        values.set(key, cellValue(index, measure));
      }
    }
  }
  return { values, complete };
}

// Start the shared read at invocation. The first dispatch and all recovery
// requests check ownership without adopting a later workbook's context.
const valueBatcher = new FunctionBatcher(async () => {
  const original = await requireFullContext();
  const execute: BatchExecutor = async (...args) => {
    await assertContextCurrent(original);
    return batchExecute(original, ...args);
  };
  const key = contextKeyPrefix(original) + JSON.stringify([
    original.generation, original.dateAnchor, original.modelSlug, original.modelName,
  ]);
  return { key, execute };
});

// Export the batcher for testing.
export { valueBatcher as _valueBatcher };
/** Exported for the functions harness, which has no pane to open the workbook's session. */
export { restoreFunctionContext };

// ---------------------------------------------------------------------------
// TESSALLITE.VALUE — connectionless measure value with optional filters
// ---------------------------------------------------------------------------

function validMember(value: unknown): value is string | number {
  return typeof value === 'string' || (typeof value === 'number' && Number.isFinite(value)
    && !unsafeWholeNumber(value));
}

function parseFilterPairs(
  args: (string | number | undefined | null | boolean)[],
  readValue: (value: string | number) => FormulaMember | undefined,
): FormulaFilter[] | null {
  const filters: FormulaFilter[] = [];
  for (let i = 0; i < args.length; i += 2) {
    const col = args[i];
    const val = args[i + 1];
    if (col == null && val == null) continue;
    if (typeof col !== 'string' || col === '' || !validMember(val)) return null;
    const selection = readValue(val);
    if (selection === undefined) return null;
    filters.push([col, selection]);
  }
  return filters;
}

/** VALUE pairs: accept non-empty text or numeric cell values. */
export function parseFilterArgs(...args: (string | number | undefined | null | boolean)[]): FormulaFilter[] | null {
  return parseFilterPairs(args, value => (value === '' ? undefined : value));
}

/** The governed selection of one analytical formula, or the reason its arguments are refused. */
type MeasureSelection = { filters: FormulaFilter[]; noData: string } | string;

/**
 * The one analytical path behind VALUE, MEMBERVALUE, LISTVALUE and
 * LISTMEMBERVALUE: validate model and measure, let the formula build its
 * selection, run it through the shared governed batcher and convert a missing
 * result or a failure to the Excel error.
 */
async function evaluateMeasure(
  model: string,
  measure: string,
  select: (measure: string) => MeasureSelection,
): Promise<number | string> {
  // Argument errors are raised outside try so CF Error throws propagate directly.
  if (!model || typeof model !== 'string') {
    return makeFunctionError('invalidValue', formulaText.model());
  }
  if (!measure || typeof measure !== 'string') {
    return makeFunctionError('invalidValue', formulaText.measure());
  }
  const selection = select(measure);
  if (typeof selection === 'string') return makeFunctionError('invalidValue', selection);
  try {
    const result = await valueBatcher.enqueue(model, measure, selection.filters);
    if (result === null) return makeFunctionError('notAvailable', selection.noData);
    return result;
  } catch (e) {
    return formulaFailure(e, model, measure);
  }
}

function filterSelection(measure: string, filters: FormulaFilter[] | null, invalid: string): MeasureSelection {
  return filters === null ? invalid : { filters, noData: formulaText.measureEmpty(measure) };
}

/** One dimension member; `member` undefined means the member argument is refused. */
function memberSelection(
  measure: string,
  dimension: string,
  member: FormulaMember | undefined,
  invalidMember: string,
): MeasureSelection {
  if (!dimension || typeof dimension !== 'string') return formulaText.dimension();
  if (member === undefined) return invalidMember;
  return { filters: [[dimension, member]], noData: formulaText.memberEmpty(measure, dimension, member) };
}

async function tessalliteValue(
  model: string,
  measure: string,
  filterColumn1?: string | null,
  filterValue1?: string | number | null,
  filterColumn2?: string | null,
  filterValue2?: string | number | null,
  filterColumn3?: string | null,
  filterValue3?: string | number | null,
  filterColumn4?: string | null,
  filterValue4?: string | number | null,
): Promise<number | string> {
  return evaluateMeasure(model, measure, name => filterSelection(name, parseFilterArgs(
    filterColumn1, filterValue1,
    filterColumn2, filterValue2,
    filterColumn3, filterValue3,
    filterColumn4, filterValue4,
  ), formulaText.filter()));
}

// ---------------------------------------------------------------------------
// TESSALLITE.KPI — connectionless KPI property by name
// ---------------------------------------------------------------------------

async function tessalliteKpi(
  model: string,
  kpiName: string,
  property: string,
): Promise<number | string> {
  // Arg validation outside try so CF Error throws propagate directly.
  if (!model || typeof model !== 'string') {
    return makeFunctionError('invalidValue', formulaText.model());
  }
  if (!kpiName || typeof kpiName !== 'string' || !kpiName.trim()) {
    return makeFunctionError('invalidValue', formulaText.kpi());
  }
  if (!property || typeof property !== 'string') {
    return makeFunctionError('invalidValue', formulaText.property());
  }
  const prop = property.toLowerCase().trim();
  if (prop !== 'value' && prop !== 'goal' && prop !== 'status' && prop !== 'trend') {
    return makeFunctionError('invalidValue', formulaText.invalidProperty());
  }
  try {
    const ctx = await requireFullContext();
    assertFormulaModelMatchesActiveContext(model, ctx);
    purgeForeignProfileEntries(ctx);

    const kpisResponse = await getKpiListCached(ctx);
    const matches = kpisResponse.filter(k => k.name === kpiName);
    if (matches.length > 1) {
      return makeFunctionError('notAvailable', formulaText.ambiguousKpi(kpiName));
    }
    const [kpi] = matches;
    if (!kpi) {
      return makeFunctionError('notAvailable', formulaText.unknownKpi(kpiName));
    }
    // The author may mean the KPI displayed under this name, so neither is chosen.
    if (kpisResponse.some(k => k.id !== kpi.id && k.display_name === kpiName)) {
      return makeFunctionError('notAvailable', formulaText.kpiNameClash(kpiName));
    }

    const ev = await evalKpiCached(kpi.id, ctx);
    const value = ev[prop];
    if (value == null) return makeFunctionError('notAvailable', missingKpiProperty(prop, kpiName));
    return kpiFormulaNumber(value);
  } catch (e) {
    return formulaFailure(e);
  }
}

// ---------------------------------------------------------------------------
// TESSALLITE.MEMBERVALUE — value for a specific dimension member
// ---------------------------------------------------------------------------

async function tessalliteMemberValue(
  model: string,
  measure: string,
  dimension: string,
  member: string | number | null,
  matchNull?: boolean | null,
): Promise<number | string> {
  const selected = matchNull != null && typeof matchNull !== 'boolean'
    ? undefined
    : matchNull ? (member == null || member === '' ? null : undefined)
    : validMember(member) ? member : undefined;
  return evaluateMeasure(model, measure, name => memberSelection(
    name, dimension, selected, formulaText.member(),
  ));
}

// ---------------------------------------------------------------------------
// TESSALLITE.LISTVALUE / TESSALLITE.LISTMEMBERVALUE — list-aware selections
// ---------------------------------------------------------------------------

/**
 * LISTVALUE pairs: each value is a LISTBYID worksheet identity. Empty text is
 * the empty-text member, the SQL NULL identity becomes IS NULL and typed text
 * decodes to its original literal text.
 */
export function parseListFilterArgs(...args: (string | undefined | null | boolean)[]): FormulaFilter[] | null {
  return parseFilterPairs(args, value => typeof value === 'string' ? decodeSqlListCell(value) : undefined);
}

async function tessalliteListValue(
  model: string,
  measure: string,
  filterColumn1?: string | null,
  filterValue1?: string | null,
  filterColumn2?: string | null,
  filterValue2?: string | null,
  filterColumn3?: string | null,
  filterValue3?: string | null,
  filterColumn4?: string | null,
  filterValue4?: string | null,
): Promise<number | string> {
  return evaluateMeasure(model, measure, name => filterSelection(name, parseListFilterArgs(
    filterColumn1, filterValue1,
    filterColumn2, filterValue2,
    filterColumn3, filterValue3,
    filterColumn4, filterValue4,
  ), formulaText.listFilter()));
}

async function tessalliteListMemberValue(
  model: string,
  measure: string,
  dimension: string,
  member: string,
): Promise<number | string> {
  const selected = typeof member === 'string' ? decodeSqlListCell(member) : undefined;
  return evaluateMeasure(model, measure, name => memberSelection(
    name, dimension, selected, formulaText.listMember(),
  ));
}

// ---------------------------------------------------------------------------
// Legacy ID-based functions (TESSALLITE.LISTBYID / KPIVALUE / KPIGOAL /
// KPISTATUS) — retained for backward compatibility, same TESSALLITE namespace.
// ---------------------------------------------------------------------------

// One volatile spill feeds a fixed, overwrite-confirmed range of native
// CUBEMEMBER cells. Do not reuse LISTBYID's caption cache on recalculation.
async function tessListRefs(id: string, dimension: string, selection: string, count: number) {
  try {
    const ctx = await requireFullContext();
    const scope: import('./types/tessallite').ListRefreshScope = JSON.parse(selection);
    const { model, persona, group, personas, groups } = scope;
    if (!Number.isSafeInteger(count) || count <= 0 || !dimension.trim()) {
      return makeFunctionError('invalidValue', localizeCellMessage(CELL_MESSAGES.badRequest));
    }
    if (model !== ctx.modelId || persona !== ctx.personaId || group !== ctx.factGroupId) {
      throw new Error(CELL_MESSAGES.listContext);
    }
    const params = new URLSearchParams(consumptionQuery(ctx.personaId, ctx.factGroupId));
    params.set('worksheet_dimension', dimension);
    params.set('client_kind', 'plugin');
    if (ctx.deployedVersionId) params.set('expected_deployed_version_id', ctx.deployedVersionId);
    for (const [key, value] of Object.entries(personas)) params.append('model_persona', `${key}:${value}`);
    for (const [key, value] of Object.entries(groups)) params.append('model_fact_group', `${key}:${value}`);
    const result = await apiRequest<PreviewResult>(
      `/api/v1/projects/${ctx.projectId}/models/${ctx.modelId}/named-sets/${encodeURIComponent(id)}/preview?${params}`,
      'POST', undefined, ctx,
    );
    if (result.warnings?.length) {
      return makeFunctionError('notAvailable', listWarningMessage(result.warnings));
    }
    if (result.truncated !== false || result.total_count !== result.items.length) {
      throw new Error(CELL_MESSAGES.listIncomplete);
    }
    if (result.items.some(item => typeof item.member_ref !== 'string' || !item.member_ref.trim())) {
      throw new Error(CELL_MESSAGES.listReferences);
    }
    if (result.total_count !== count) {
      throw new Error(CELL_MESSAGES.listSize);
    }
    return result.items.map(item => [item.member_ref!]);
  } catch (error) {
    if (typeof CustomFunctions !== 'undefined' && CustomFunctions.Error && error instanceof CustomFunctions.Error) throw error;
    return makeFunctionError('notAvailable', localizeCellMessage(safeErrorMessage(error)));
  }
}

function tessListById(
  namedSetId: string,
  invocation: CustomFunctions.StreamingInvocation<unknown>,
): void {
  let cancelled = false;
  invocation.onCanceled = () => { cancelled = true; };

  (async () => {
    try {
      const ctx = await requireFullContext();
      purgeForeignProfileEntries(ctx);
      const key = cacheKey(ctx, namedSetId);
      const cached = listCache.get(key);
      if (cached && Date.now() - cached.ts < CACHE_TTL_MS) {
        invocation.setResult(cached.data);
        return;
      }

      const result = await apiRequest<PreviewResult>(
        `/api/v1/projects/${ctx.projectId}/models/${ctx.modelId}/named-sets/${namedSetId}/preview`
        + consumptionQuery(ctx.personaId, ctx.factGroupId) + '&client_kind=plugin',
        'POST',
        undefined,
        ctx,
      );

      if (cancelled) return;

      const isSqlList = result.items.some(item => item.sql_membership);
      const reason = result.warnings?.length
        ? listWarningMessage(result.warnings)
        : result.truncated ? listLimitMessage(result.total_count, result.items.length, isSqlList) : undefined;
      if (reason) {
        const error = functionErrorValue('notAvailable', reason);
        invocation.setResult(typeof error === 'string' ? [[error]] : error);
        return;
      }

      if (result.items.length === 0) {
        // An empty dynamic array is the only faithful representation of an
        // empty set. A synthetic caption becomes a real member in Excel and
        // can be selected or persisted as if it came from the model.
        const emptyGrid: string[][] = [];
        listCache.set(key, { data: emptyGrid, ts: Date.now() });
        invocation.setResult(emptyGrid);
        return;
      }

      const grid = result.items.map((item) => [item.sql_membership ? sqlListCell(item.key) : item.caption]);
      listCache.set(key, { data: grid, ts: Date.now() });
      invocation.setResult(grid);
    } catch (e) {
      if (cancelled) return;
      const error = functionErrorValue('invalidValue', localizeCellMessage(safeErrorMessage(e)));
      invocation.setResult(typeof error === 'string' ? [[error]] : error);
    }
  })();
}

// Bug-6908: the ID-based KPI functions (TESSALLITE.KPIVALUE / KPIGOAL /
// KPISTATUS) route through makeFunctionError so Excel treats errors as
// structured cell errors (ISNA/IFERROR/sorting) instead of literal text.
async function tessKpiValue(kpiId: string): Promise<number | string> {
  try {
    const ev = await evalKpiCached(kpiId);
    if (ev.value == null) return makeFunctionError('notAvailable', missingKpiProperty('value'));
    return kpiFormulaNumber(ev.value);
  } catch (e) {
    return formulaFailure(e);
  }
}

async function tessKpiGoal(kpiId: string): Promise<number | string> {
  try {
    const ev = await evalKpiCached(kpiId);
    if (ev.goal == null) return makeFunctionError('notAvailable', missingKpiProperty('goal'));
    return kpiFormulaNumber(ev.goal);
  } catch (e) {
    return formulaFailure(e);
  }
}

async function tessKpiStatus(kpiId: string): Promise<number | string> {
  try {
    const ev = await evalKpiCached(kpiId);
    if (ev.status === null) return makeFunctionError('notAvailable', missingKpiProperty('status'));
    return ev.status;
  } catch (e) {
    return formulaFailure(e);
  }
}

async function evalKpiCached(kpiId: string, resolvedContext?: FullContext): Promise<KpiEvalResult> {
  const ctx = resolvedContext ?? await requireFullContext();
  purgeForeignProfileEntries(ctx);
  const key = cacheKey(ctx, kpiId);
  const cached = kpiCache.get(key);
  if (cached && Date.now() - cached.ts < CACHE_TTL_MS) return cached.data;
  const existing = kpiEvaluationInFlight.get(key);
  if (existing) return existing;

  // FR-04: capture the generation at request start so a refresh that clears
  // caches between request and response does not let this stale result
  // overwrite the post-refresh cache entry.
  const startEpoch = contextReadEpoch;

  // Bug-9881: KPI evaluation is a CONSUMPTION read like every other. Without
  // deployed_only the cell showed the number a modeller's unsaved draft
  // produces, not the deployed one — a wrong number in a spreadsheet.
  const request = apiRequest<KpiEvalResult>(
    `/api/v1/projects/${ctx.projectId}/models/${ctx.modelId}/kpis/${kpiId}/evaluate`
    + consumptionQuery(ctx.personaId, ctx.factGroupId),
    'POST',
    undefined,
    ctx,
  ).then((data) => {
    const outcome = kpiWorksheetOutcome(data);
    if (outcome === 'restricted') throw new Error(CELL_MESSAGES.rowSecurityDenyAll);
    if (outcome === 'withheld') throw new Error(CELL_MESSAGES.kpiUnavailable);
    if (outcome !== 'ok') throw new Error(CELL_MESSAGES.kpiEvaluationFailed);
    if (contextReadEpoch === startEpoch) {
      kpiCache.set(key, { data, ts: Date.now() });
    }
    return data;
  }).finally(() => {
    if (kpiEvaluationInFlight.get(key) === request) {
      kpiEvaluationInFlight.delete(key);
    }
  });
  kpiEvaluationInFlight.set(key, request);
  return request;
}

// ---------------------------------------------------------------------------
// TESSALLITE.DIAG — diagnostic function to debug storage/runtime state
// ---------------------------------------------------------------------------

async function tessalliteDiag(): Promise<string> {
  const parts: string[] = [];

  // 1. Check OfficeRuntime availability
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const global = globalThis as any;
  if (typeof global.OfficeRuntime === 'undefined') {
    parts.push('RT=NO');
    return parts.join(' | ');
  }

  const storageApi = global.OfficeRuntime.storage;
  if (!storageApi) {
    parts.push('STOR=NO');
    return parts.join(' | ');
  }
  parts.push('STOR=OK');

  // 2. Read the same one-shot context snapshot used by real formula execution.
  // One bounded probe avoids the former three sequential 3-second waits.
  let stored: Awaited<ReturnType<typeof getFunctionRuntimeContext>>;
  try {
    stored = await withTimeout(getFunctionRuntimeContext(), CONTEXT_READ_TIMEOUT_MS);
    parts.push('CTX=OK');
  } catch (e) {
    if (e instanceof Error && e.message.startsWith('timeout_')) {
      parts.push('CTX=TIMEOUT');
    } else {
      const errorCode = e && typeof e === 'object' && 'code' in e
        ? String((e as { code?: unknown }).code)
        : e instanceof Error ? e.name : 'ERROR';
      const safeCode = /^[A-Za-z0-9_.-]{1,40}$/.test(errorCode) ? errorCode : 'ERROR';
      parts.push(`CTX=ERR:${safeCode}`);
    }
    return parts.join(' | ');
  }

  parts.push(`SLUG=${stored.modelContext?.modelSlug || 'NULL'}`);
  parts.push(`MNAME=${stored.modelContext?.modelName || 'NULL'}`);
  const serverUrl = stored.profile?.serverUrl || '';
  parts.push(`URL=${serverUrl ? 'OK' : 'NO_PROFILE'}`);
  setCfHeartbeat();

  // 3. Test fetch to health endpoint.
  if (serverUrl) {
    try {
      const res = await withTimeout(
        fetch(`${serverUrl.replace(/\/$/, '')}/health`, {
          method: 'GET',
          credentials: 'omit',
        }),
        5000,
      );
      parts.push(`FETCH=${res.status}`);
    } catch {
      parts.push('FETCH=FAIL');
    }
  }

  return parts.join(' | ');
}

// ---------------------------------------------------------------------------
// Registration
// ---------------------------------------------------------------------------

if (typeof CustomFunctions !== 'undefined') {
  // All IDs resolve under the single published TESSALLITE namespace (see the
  // F-025-02 note in the file header). associate() binds the ID, not a
  // namespace — there is no separate TESS.* namespace.

  // Name-based functions: TESSALLITE.VALUE / KPI / MEMBERVALUE and the
  // list-aware LISTVALUE / LISTMEMBERVALUE forms
  CustomFunctions.associate('VALUE', tessalliteValue);
  CustomFunctions.associate('KPI', tessalliteKpi);
  CustomFunctions.associate('MEMBERVALUE', tessalliteMemberValue);
  CustomFunctions.associate('LISTVALUE', tessalliteListValue);
  CustomFunctions.associate('LISTMEMBERVALUE', tessalliteListMemberValue);

  // ID-based functions (backward-compatible): TESSALLITE.LISTBYID / KPIVALUE /
  // KPIGOAL / KPISTATUS
  CustomFunctions.associate('LISTREFS', tessListRefs);
  CustomFunctions.associate('LISTBYID', tessListById);
  CustomFunctions.associate('KPIVALUE', tessKpiValue);
  CustomFunctions.associate('KPIGOAL', tessKpiGoal);
  CustomFunctions.associate('KPISTATUS', tessKpiStatus);

  // Diagnostic: TESSALLITE.DIAG
  CustomFunctions.associate('DIAG', tessalliteDiag);

}
