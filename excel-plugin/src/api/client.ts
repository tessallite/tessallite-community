import { classifyFailure, filterMemberCounts } from '../utils/serviceFailure';
/**
 * Core API client for Tessallite services.
 * All calls use JWT bearer authentication with this pane's own session.
 */

import { interpolate } from '../i18n/runtime';
import { strings } from '../i18n/strings';
import { readSharedJwt, removeJwt, withSessionLock } from '../utils/storage';
import { logApiEvent, logError } from '../utils/diagnostics';
import { StreamError } from '@tessallite/shared-ui';
import { withTimeout } from '../utils/withTimeout';

let baseUrl = '';
let sessionJwt: string | null = null;
let onUnauthorized: ((jwt: string) => void) | null = null;
let signIn = 0;

export function signInGeneration() {
  return signIn;
}

/** Rotate the credential without starting another sign-in. */
export function rotateSessionJwt(jwt: string) {
  sessionJwt = jwt;
}

/**
 * Bind this pane to a server and the sign-in token issued by that server.
 * Office storage is one store per machine, shared by the pane of every open
 * workbook, so a token read from it can belong to another workbook's sign-in
 * and another server. The pane keeps its own token with its own server.
 */
export function configureApiClient(serverUrl: string, on401?: (jwt: string) => void, jwt: string | null = null) {
  signIn++;
  baseUrl = serverUrl.replace(/\/$/, '');
  sessionJwt = jwt;
  onUnauthorized = on401 ?? null;
}

/** The server and token this pane signed in with. */
export function getApiClientSession(): { serverUrl: string; jwt: string | null } {
  return { serverUrl: baseUrl, jwt: sessionJwt };
}

/**
 * End the session a rejected request was sent with. A late rejection of a
 * token this pane has already replaced leaves the new session alone. The pane
 * session ends at once; shared storage is cleaned up afterwards, behind the
 * session lock, and only while it still holds that same token. The pane owns workbook invalidation when mounted.
 */
function dropSession(rejected: string | null, generation: number): void {
  if (generation !== signIn || !rejected || sessionJwt !== rejected) return;
  signIn++;
  sessionJwt = null;
  if (onUnauthorized) return onUnauthorized(rejected);
  withSessionLock(async () => {
    if ((await readSharedJwt()) === rejected) await removeJwt();
  }).catch(error => {
    logError(`A refused sign-in could not be removed from shared storage: ${error instanceof Error ? error.message : String(error)}`);
  });
}

export class ApiError extends Error {
  status: number;
  body: unknown;

  constructor(status: number, body: unknown) {
    super(formatApiError({ status, body }));
    this.status = status;
    this.body = body;
  }
}

const MAX_SAFE_RETRIES = 3;
const BASE_DELAY_MS = 1000;

/**
 * Bug-9755: wall-clock ceiling for a task-pane request, mirroring the
 * ceiling `functions.ts::apiRequest` got for Bug-9749 — same shared `fetch`
 * primitive, same unbounded-await exposure (no ceiling means an unsettled
 * promise here freezes whatever UI is awaiting it, e.g. a spinner that never
 * clears, rather than a cell stuck at `#GETTING_DATA`). Duplicated locally
 * rather than imported: `client.ts` serves the pane and
 * `functions.ts` keeps the formulas' own request path.
 */
const REQUEST_TIMEOUT_MS = 30_000;

export interface RequestOptions {
  signal?: AbortSignal;
}

/**
 * Keep a caller abort connected for the whole fetch, including response-body
 * consumption. `AbortSignal.any` is available on current WebView2; the linked
 * controller fallback preserves the same contract on older hosts.
 */
function composeAbortSignals(
  callerSignal: AbortSignal | undefined,
  internalSignal: AbortSignal | undefined,
): AbortSignal | undefined {
  if (!callerSignal) return internalSignal;
  if (!internalSignal) return callerSignal;

  const signalConstructor =
    typeof AbortSignal !== 'undefined'
      ? (AbortSignal as typeof AbortSignal & {
          any?: (signals: AbortSignal[]) => AbortSignal;
        })
      : undefined;
  if (typeof signalConstructor?.any === 'function') {
    return signalConstructor.any([callerSignal, internalSignal]);
  }

  const linkedController = new AbortController();
  const relayAbort = () => linkedController.abort();
  if (callerSignal.aborted || internalSignal.aborted) {
    relayAbort();
  } else {
    callerSignal.addEventListener('abort', relayAbort, { once: true });
    internalSignal.addEventListener('abort', relayAbort, { once: true });
  }
  return linkedController.signal;
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  retries = 0,
  options: RequestOptions = {},
): Promise<T> {
  const generation = signIn;
  const jwt = sessionJwt;
  if (options.signal?.aborted) throw createAbortError();
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    'X-Tessallite-Client': 'excel',
  };
  if (jwt) {
    headers['Authorization'] = `Bearer ${jwt}`;
  }

  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const requestSignal = composeAbortSignals(options.signal, controller?.signal);
  const startMs = Date.now();
  let res: Response;
  try {
    res = await withTimeout(
      fetch(`${baseUrl}${path}`, {
        method,
        headers,
        credentials: 'omit',
        body: body ? JSON.stringify(body) : undefined,
        ...(requestSignal ? { signal: requestSignal } : {}),
      }),
      REQUEST_TIMEOUT_MS,
    );
  } catch (e) {
    if (e instanceof Error && e.message.startsWith('timeout_')) {
      controller?.abort();
      logError(`API timeout on ${path} after ${REQUEST_TIMEOUT_MS}ms`);
      throw new ApiError(0, null);
    }
    throw e;
  }
  const durationMs = Date.now() - startMs;

  if (res.status === 401) {
    logApiEvent(path, 401, durationMs);
    dropSession(jwt, generation);
    throw new ApiError(401, null);
  }

  if (!res.ok) {
    logApiEvent(path, res.status, durationMs);
    if (method === 'GET' && res.status >= 500 && retries < MAX_SAFE_RETRIES) {
      if (options.signal?.aborted) throw createAbortError();
      const delay = BASE_DELAY_MS * Math.pow(2, retries);
      await new Promise(r => setTimeout(r, delay));
      if (generation !== signIn || options.signal?.aborted) throw createAbortError();
      return request<T>(method, path, body, retries + 1, options);
    }

    let errorBody: unknown;
    try {
      const text = await withTimeout(res.text(), REQUEST_TIMEOUT_MS);
      try { errorBody = JSON.parse(text); } catch { errorBody = text; }
    } catch { errorBody = `${res.status} ${res.statusText}`; }
    logError(`API ${res.status} on ${path}`);
    throw new ApiError(res.status, errorBody);
  }

  logApiEvent(path, res.status, durationMs);
  // Bug-1095: 204 No Content (and other empty-body 2xx, e.g. the turn-feedback
  // route) carry no JSON. Calling res.json() on an empty body rejects, which
  // would surface a spurious failure on an otherwise-successful POST. Return
  // undefined for empty bodies.
  if (res.status === 204) {
    return undefined as T;
  }
  // Bug-9755: headers can arrive while the body never does; the ceiling covers
  // the body read too, matching Bug-9749's coverage of `functions.ts::apiRequest`.
  let text: string;
  try {
    text = await withTimeout(res.text(), REQUEST_TIMEOUT_MS);
  } catch (e) {
    if (e instanceof Error && e.message.startsWith('timeout_')) {
      logError(`API timeout reading response body on ${path} after ${REQUEST_TIMEOUT_MS}ms`);
      throw new ApiError(0, null);
    }
    throw e;
  }
  if (!text) {
    return undefined as T;
  }
  return JSON.parse(text) as T;
}

function safeGet<T>(path: string, options?: RequestOptions): Promise<T> {
  return request<T>('GET', path, undefined, 0, options);
}

export const apiClient = {
  get: safeGet,
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, body),
  put: <T>(path: string, body?: unknown) => request<T>('PUT', path, body),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, body),
  delete: <T>(path: string) => request<T>('DELETE', path),
};

export async function streamRequest(
  path: string,
  body: unknown,
  signal?: AbortSignal,
  extraHeaders?: Record<string, string>,
): Promise<Response> {
  const generation = signIn;
  const jwt = sessionJwt;
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    // Bug-6596: callers may forward per-request headers (e.g. the Bug-6521
    // Idempotency-Key) without losing the JWT auth this helper injects.
    ...(extraHeaders ?? {}),
  };
  if (jwt) {
    headers['Authorization'] = `Bearer ${jwt}`;
  }

  // Bug-9805: keep the caller's cancellation separate from the transport
  // deadline. The shared stream driver retries typed timeout failures, while
  // an AbortError remains a user cancellation and must stop that retry loop.
  const internalController =
    typeof AbortController !== 'undefined' ? new AbortController() : null;
  if (signal?.aborted) {
    internalController?.abort();
    throw createAbortError();
  }

  let removeCallerAbortListener = () => {};
  const callerAbort = signal
    ? new Promise<Response>((_, reject) => {
        const onAbort = () => {
          internalController?.abort();
          reject(createAbortError());
        };
        signal.addEventListener('abort', onAbort, { once: true });
        removeCallerAbortListener = () => signal.removeEventListener('abort', onAbort);
      })
    : null;

  // Keep the caller relay alive after headers resolve. The stream driver owns
  // the body reader, but this client owns the fetch transport and must continue
  // propagating caller cancellation until that body is fully consumed.
  const requestSignal = composeAbortSignals(signal, internalController?.signal);
  const fetchPromise = Promise.resolve().then(() => fetch(`${baseUrl}${path}`, {
    method: 'POST',
    headers,
    credentials: 'omit',
    body: JSON.stringify(body),
    ...(requestSignal ? { signal: requestSignal } : {}),
  }));
  let timeoutHandle: ReturnType<typeof setTimeout> | undefined;
  const headerTimeout = new Promise<Response>((_, reject) => {
    timeoutHandle = setTimeout(() => {
      internalController?.abort();
      reject(new StreamError(
        'timeout',
        'The stream request timed out before response headers arrived.',
      ));
    }, REQUEST_TIMEOUT_MS);
  });

  let res: Response;
  try {
    const pending: Promise<Response>[] = [fetchPromise, headerTimeout];
    if (callerAbort) pending.push(callerAbort);
    res = await Promise.race(pending);
  } finally {
    if (timeoutHandle !== undefined) clearTimeout(timeoutHandle);
    removeCallerAbortListener();
  }

  if (res.status === 401) {
    dropSession(jwt, generation);
    throw new ApiError(401, null);
  }

  if (!res.ok) {
    let errorBody: unknown;
    try {
      const text = await res.text();
      try { errorBody = JSON.parse(text); } catch { errorBody = text; }
    } catch { errorBody = `${res.status} ${res.statusText}`; }
    throw new ApiError(res.status, errorBody);
  }

  return res;
}

function createAbortError(): Error {
  if (typeof DOMException !== 'undefined') {
    return new DOMException('The operation was aborted.', 'AbortError');
  }
  const error = new Error('The operation was aborted.');
  error.name = 'AbortError';
  return error;
}

export function formatApiError(err: Pick<ApiError, 'status' | 'body'>, refreshing = false): string {
  const reason = classifyFailure(err.status, err.body);
  if (refreshing && (reason === 'badRequest' || reason === 'invalid' || reason === 'missing')) {
    return strings.errors.rebuild;
  }
  if (reason === 'filterMembers') return interpolate(strings.errors.filterMembers, filterMemberCounts(err.body));
  return strings.errors[reason];
}
