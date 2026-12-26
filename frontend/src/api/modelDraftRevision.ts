import axios, { type AxiosRequestConfig, type AxiosResponse, type InternalAxiosRequestConfig } from "axios";
import { useModelEditorStore } from "../store/useModelEditorStore";
import { validateResponseSession } from "./browserSession";

/**
 * Carries the open model's draft revision on every write to that model, so the
 * model service refuses a write made from a stale view of the shared draft
 * (another tab or another modeller changed it since this tab loaded it).
 *
 * Writes to the open model are sent one at a time. Each response returns the
 * revision the write moved the draft to, and the next write must carry it:
 * two writes in flight together would otherwise both carry the same revision
 * and the second would be refused although nothing changed elsewhere.
 *
 * A write keeps the revision of the editor session it was made in, even when
 * the editor closes or another opening starts while it waits its turn: it was
 * made from that view, so the model service still checks it against that view.
 * Its answer advances only that session's revision and never changes the
 * revision or conflict state of a later opening, even of the same model: that
 * opening has not necessarily loaded what the write changed. An answer for a
 * browser sign-in that has since been replaced changes nothing.
 */
const MODEL_REVISION_HEADER = "X-Model-Revision";
const MODEL_PATH_RE = /\/api\/v1\/projects\/[^/]+\/models\/([^/?#]+)([^?#]*)/;
const READ_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

/** One opening of a model in the editor, and the revision its writes carry. */
type EditContext = { modelId: string; session: number; revision: number | null };

let previousWrite: Promise<unknown> = Promise.resolve();
let openContext: EditContext | null = null;
const requestContexts = new WeakMap<InternalAxiosRequestConfig, EditContext>();

function currentEditContext(modelId: string): EditContext | null {
  const { modelId: openModelId, editSession, draftRevision } = useModelEditorStore.getState();
  if (openModelId !== modelId) return null;
  if (openContext?.session !== editSession) {
    openContext = { modelId, session: editSession, revision: draftRevision };
  }
  return openContext;
}

export type DraftWriteConfig = AxiosRequestConfig & { capturedEditContext: () => EditContext | null };

/** Bind a write whose payload must wait for an earlier acknowledgement to the
 * editor opening that requested it. Read its revision when the write is sent. */
export function captureModelDraftWrite(modelId: string): DraftWriteConfig {
  const context = currentEditContext(modelId);
  return { capturedEditContext: () => context };
}

function contextOfWrite(config: InternalAxiosRequestConfig): EditContext | null {
  if (READ_METHODS.has((config.method ?? "get").toUpperCase())) return null;
  const match = MODEL_PATH_RE.exec(config.url ?? "");
  if (!match) return null;
  const capture = (config as Partial<DraftWriteConfig>).capturedEditContext;
  const context = capture ? capture() : currentEditContext(match[1]);
  return context?.modelId === match[1] ? context : null;
}

/** The draft revision a model-service response carries, or null. The model
 *  and pending-changes reads and every accepted editor write return it. */
export function draftRevisionOf(response: Pick<AxiosResponse, "headers">): number | null {
  const raw = response.headers?.["x-model-revision"];
  const revision = raw === undefined || raw === null || raw === "" ? NaN : Number(raw);
  return Number.isInteger(revision) ? revision : null;
}

function newest(current: number | null, revision: number): number {
  return current === null ? revision : Math.max(current, revision);
}

function observe(context: EditContext, response: AxiosResponse | undefined): void {
  if (!response) return;
  const editor = useModelEditorStore.getState();
  const sameSession = editor.editSession === context.session;
  if (response.headers?.["x-model-revision-conflict"] !== undefined) {
    // Refused writes from an editor session that has since closed reach the
    // modeller through the caller's error path, not the open model's notice.
    if (sameSession) editor.markRevisionConflict(context.modelId);
    return;
  }
  const revision = draftRevisionOf(response);
  if (response.status >= 200 && response.status < 300 && revision !== null) {
    context.revision = newest(context.revision, revision);
    if (sameSession) editor.adoptDraftRevision(context.modelId, revision);
  }
}

/** Empty for the model itself, undefined outside the current editing session. */
export function currentEditorWritePath(config: InternalAxiosRequestConfig): string | undefined {
  if (requestContexts.get(config)?.session !== useModelEditorStore.getState().editSession) return undefined;
  return MODEL_PATH_RE.exec(config.url ?? "")?.[2].replace(/\/$/, "");
}

/** Apply a refused write after the client has handled and validated its sign-in. */
export function observeRejectedDraftWrite(
  config: InternalAxiosRequestConfig | undefined,
  response: AxiosResponse | undefined,
): void {
  const context = config && requestContexts.get(config);
  if (context) observe(context, response);
}

/** Request interceptor step: route a write to the open model through the
 *  revision-carrying, one-at-a-time transport. Other requests are unchanged. */
export function sendWithDraftRevision(config: InternalAxiosRequestConfig): InternalAxiosRequestConfig {
  const context = contextOfWrite(config);
  if (!context) return config;
  requestContexts.set(config, context);
  const transport = axios.getAdapter(config.adapter);
  config.adapter = (request) => {
    const result = previousWrite.then(async () => {
      if (context.revision !== null) {
        request.headers.set(MODEL_REVISION_HEADER, String(context.revision));
      }
      const response = await transport(request);
      validateResponseSession(request);
      observe(context, response);
      return response;
    });
    previousWrite = result.catch(() => undefined);
    return result;
  };
  return config;
}
