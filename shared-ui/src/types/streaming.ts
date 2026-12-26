export interface StreamCallbacks {
  onEvent: (eventName: string, data: Record<string, unknown>) => void;
  onError: (error: Error) => void;
  onComplete: () => void;
}

/**
 * Lifecycle authority for one logical send.
 *
 * `signal` cancels the transport and `isCurrent` protects callbacks that may
 * arrive after a caller has superseded the send without being able to cancel
 * the underlying promise immediately.
 */
export interface StreamLifecycleOptions {
  signal?: AbortSignal;
  isCurrent?: () => boolean;
}

export interface CompoundStep {
  step_number: number;
  title?: string;
  status: string;
  row_count?: number;
  preview_row?: Record<string, unknown>;
}

// Bug-8370 — a typed taxonomy for stream failures. Every failure path in
// messagesStream.ts throws/reports a StreamError carrying one of these
// codes instead of a raw Error with a hardcoded English message, so the UI
// boundary (ChatCanvas) can resolve a friendly, i18n-backed message instead
// of surfacing engine text verbatim to the user (the Bug-8370 defect: raw
// messagesStream.ts strings reached the toast via `err.message`).
export type StreamErrorCode =
  | "http_error" // non-OK / bodyless response from the stream endpoint
  | "timeout" // no data received within the read timeout
  | "unexpected_end" // stream closed with no terminal event (Bug-7380)
  | "connection_lost" // dropped mid-stream after meaningful content arrived
  | "network_error"; // transport failure, retries exhausted, nothing received

export class StreamError extends Error {
  readonly code: StreamErrorCode;

  constructor(code: StreamErrorCode, message: string, readonly status?: number, readonly contextChanged = false) {
    super(message);
    this.name = "StreamError";
    this.code = code;
  }
}

// One i18n key per code — a lookup TABLE, not a v5-style `err.code in t`.
// `in` tests object-key membership; `t` is the translator FUNCTION, so
// `err.code in t` only ever tested the code against Function.prototype's own
// property names ("call", "length", "name", ...) — never a real result, and
// never the intended lookup. This keys a `Map` by the STRING code and
// calls t(key) via `.get()`; a code this map does not recognise (or a non-StreamError)
// degrades to the existing generic connection-error copy rather than
// throwing or leaking raw engine text.
//
// Round-2 fix (F-L3-R1-01) — a PLAIN OBJECT lookup (`{...}[key]`) is not
// actually safe against every unrecognised string key: it also resolves
// inherited Object.prototype members ("constructor", "toString",
// "hasOwnProperty", "valueOf", ...). An unrecognised/future code that
// happens to be literally "constructor" silently returned the inherited
// FUNCTION rather than falling through to the generic message — one
// prototype chain deeper than the `err.code in t` bug this table replaced,
// but the same class of defect. A `Map` has no prototype-inherited keys for
// `.get()` to accidentally return, so it is correct by construction rather
// than correct-if-nobody-forgets-an-own-property-check; `Object.hasOwn`
// would also work but needs an ES2022 lib target this source-only package
// (and every one of its three consumers' own tsconfigs) does not carry.
const STREAM_ERROR_MESSAGE_KEYS: ReadonlyMap<StreamErrorCode, string> = new Map([
  ["http_error", "stream.error.httpError"],
  ["timeout", "stream.error.timeout"],
  ["unexpected_end", "stream.error.unexpectedEnd"],
  ["connection_lost", "stream.error.connectionLost"],
  ["network_error", "stream.error.networkError"],
]);

/** Only known service reasons and HTTP statuses may select public messages. */
export function refusalKey(error: unknown): string | undefined {
  const reason = (error as { reason?: unknown } | null)?.reason;
  if (reason === "agent_disabled") return "stream.error.disabled";
  if (reason === "conversation_not_found") return "stream.error.missing";
  if (reason === "context_changed") return "stream.error.context";
  const e = error as { status?: number; response?: { status?: number } } | null;
  const status = e?.response?.status ?? e?.status;
  if (status === 401 || status === 403) return "stream.error.denied";
  if (status === 404) return "stream.error.missing";
  if (status === 409) {
    const detail = (error as { body?: { detail?: unknown } }).body?.detail;
    if ((error instanceof StreamError && error.contextChanged) ||
        (error as { context_changed?: boolean }).context_changed === true ||
        (typeof detail === "string" && /context|persona|model/i.test(detail))) return "stream.error.context";
    return "stream.error.busy";
  }
  if (typeof status === "number" && status >= 400 && status < 500) return "stream.error.rejected";
}

/** A persisted turn the service refused, however the client received it. */
export function turnRefusalKey(turn: { status?: unknown; guardrail_actions?: unknown }) {
  if (turn.status !== "error" || !Array.isArray(turn.guardrail_actions)) return undefined;
  return refusalKey(turn.guardrail_actions.find((item) => item?.action === "turn_refused"));
}

/** The standalone sync fallback wraps a stored error in turn.completed. */
export function streamRefusalKey(event: string, data: Record<string, unknown>) {
  if (event === "turn.error") return refusalKey(data);
  if (event === "turn.completed") return turnRefusalKey(data);
}

export function resolveStreamErrorMessage(
  err: Error,
  t: (key: string, params?: Record<string, string | number>) => string,
): string {
  const refusal = refusalKey(err);
  if (refusal) return t(refusal);
  if (err instanceof StreamError) {
    const key = STREAM_ERROR_MESSAGE_KEYS.get(err.code);
    if (key) return t(key);
  }
  return t("chat.connectionError");
}
