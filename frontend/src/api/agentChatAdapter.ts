import { fenceStreamToIdentity } from "@tessallite/shared-ui/utils/browserIdentity";
import type {
  AgentChatAdapter,
  ConversationUpdatePayload,
  CreateConversationOptions,
} from "@tessallite/shared-ui";
import { agentApi } from "./agentApi";
import { toConversationResponse, toTurnResponse } from "@tessallite/shared-ui/utils/chatWire";
import { agentServiceBaseUrl } from "./apiBase";
import { handleRequestFailure } from "./client";
import { captureBrowserIdentity, currentSession } from "./browserSession";

// A ModelPersona PATCH must settle before a send/create reaches the agent
// service. The shared composer has no project-specific disabled prop, so the
// adapter supplies a small write barrier for this cross-request contract.
let modelPersonaWriteBarrier: { write: Promise<void>; isCurrent: () => boolean } | undefined;

function pendingModelPersonaWrite(): Promise<void> | undefined {
  if (modelPersonaWriteBarrier?.isCurrent()) return modelPersonaWriteBarrier.write;
  resetModelPersonaWriteBarrier();
  return undefined;
}

export function setModelPersonaWriteBarrier(write: Promise<unknown>): void {
  const barrier = Promise.resolve(write).then(() => undefined);
  // The barrier must remain rejected for every queued operation to fail closed.
  // Attach an observer only to prevent an unhandled-rejection report when no
  // operation is queued; callers still await the original rejected promise.
  barrier.catch(() => undefined);
  const pending = { write: barrier, isCurrent: captureBrowserIdentity() };
  modelPersonaWriteBarrier = pending;
  barrier.finally(() => {
    if (modelPersonaWriteBarrier === pending) modelPersonaWriteBarrier = undefined;
  }).catch(() => undefined);
}

export function resetModelPersonaWriteBarrier(): void {
  modelPersonaWriteBarrier = undefined;
}

export const mainAppAdapter: AgentChatAdapter = {
  getConversations: async (projectId) => {
    const list = await agentApi.listConversations(projectId);
    return list.map((c) => toConversationResponse(c));
  },

  createConversation: async (
    projectId,
    options?: CreateConversationOptions,
  ) => {
    const isCurrent = captureBrowserIdentity();
    await pendingModelPersonaWrite();
    if (!isCurrent()) throw new DOMException("Session ended", "AbortError");
    const payload: { persona_id?: string | null; pinned_model_id?: string | null; model_personas?: Record<string, string> } = {};
    if (options && "personaId" in options) {
      payload.persona_id = options.personaId ?? null;
    }
    if (options && "pinnedModelId" in options && options.pinnedModelId) {
      payload.pinned_model_id = options.pinnedModelId;
    }
    if (options?.modelPersonas) payload.model_personas = options.modelPersonas;
    const conv = await agentApi.createConversation(
      projectId,
      Object.keys(payload).length > 0 ? payload : undefined,
    );
    return toConversationResponse(conv);
  },

  getConversation: async (projectId, conversationId) => {
    const conv = await agentApi.getConversation(projectId, conversationId);
    return toConversationResponse(conv);
  },

  updateConversation: async (
    projectId,
    conversationId,
    data: ConversationUpdatePayload,
  ) => {
    const patch: Record<string, unknown> = {};
    if (data.title !== undefined) patch.title = data.title;
    if (data.persona_id !== undefined) patch.persona_id = data.persona_id;
    if (data.model_personas !== undefined) patch.model_personas = data.model_personas;
    if (data.pinned_model_id !== undefined)
      patch.pinned_model_id = data.pinned_model_id;
    const write = agentApi.patchConversation(
      projectId,
      conversationId,
      patch as { title?: string; pinned?: boolean; persona_id?: string | null },
    );
    if ("persona_id" in patch || "model_personas" in patch || "pinned_model_id" in patch) {
      setModelPersonaWriteBarrier(write);
    }
    const conv = await write;
    return toConversationResponse(conv);
  },

  deleteConversation: async (projectId, conversationId) => {
    await agentApi.deleteConversation(projectId, conversationId);
  },

  stopTurn: (projectId, conversationId, target) => agentApi.stopTurn(projectId, conversationId, target),

  getTurns: async (projectId, conversationId) => {
    const turns = await agentApi.listTurns(projectId, conversationId);
    return turns.map(toTurnResponse);
  },

  streamMessageRaw: async (projectId, conversationId, text, signal, idempotencyKey, scope) => {
    const session = currentSession();
    const isCurrent = captureBrowserIdentity(session);
    await pendingModelPersonaWrite();
    if (!isCurrent()) throw new DOMException("Session ended", "AbortError");
    if (signal?.aborted) throw new DOMException("Send context changed", "AbortError");
    const csrf = session.csrf;
    const url =
      `${agentServiceBaseUrl()}/api/v1/projects/${projectId}` +
      `/agent/conversations/${conversationId}/messages/stream`;
    const response = await fetch(url, {
      method: "POST",
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
        ...(csrf ? { "X-CSRF-Token": csrf } : {}),
        // Bug-6521 — forward the per-send idempotency key so the backend
        // dedupes the turn reservation across streaming retries.
        ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}),
      },
      body: JSON.stringify({
        text,
        ...(scope?.factGroupId ? {fact_group_id: scope.factGroupId} : {}),
        ...(scope?.modelFactGroups && Object.keys(scope.modelFactGroups).length ? {model_fact_groups: scope.modelFactGroups} : {}),
        ...(scope && "expectedModelId" in scope ? {expected_model_id: scope.expectedModelId ?? null} : {}),
        ...(scope?.expectedModelPersonas ? {expected_model_personas: scope.expectedModelPersonas} : {}),
      }),
      signal,
    });
    if (response.status === 401) handleRequestFailure(session, url, response.status);
    return fenceStreamToIdentity(response, isCurrent);
  },

  getSelectableModels: async (projectId, examples) => {
    return agentApi.getSelectableModels(projectId, examples);
  },
};
