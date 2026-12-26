import type {
  AgentChatAdapter,
  ConversationResponse,
  ConversationUpdatePayload,
  SelectableModel,
  CreateConversationOptions,
} from "@tessallite/shared-ui";
import { toConversationResponse as normalizeConversation, toTurnResponse } from "@tessallite/shared-ui/utils/chatWire";
import type { ConversationWireResponse } from "@tessallite/shared-ui/types/conversation";
import type { TurnWireResponse } from "@tessallite/shared-ui/types/turn";
import { apiClient, streamRequest, ApiError } from "./client";
import { logError } from "../utils/diagnostics";

function projectPath(projectId: string) {
  return `/api/v1/projects/${projectId}/agent`;
}

function toConversationResponse(c: ConversationWireResponse): ConversationResponse {
  return normalizeConversation(c, new Date().toISOString());
}

interface ExcelChatAdapter extends AgentChatAdapter {
  submitFeedback(projectId: string, conversationId: string, turnId: string, vote: "up" | "down"): Promise<void>;
}

export function createExcelAdapter(activeModelId: () => string | null): ExcelChatAdapter {
  let personaWrite: Promise<unknown> = Promise.resolve();
  return {
    getConversations: async (projectId) => {
      const list = await apiClient.get<ConversationWireResponse[]>(
        `${projectPath(projectId)}/conversations`,
      );
      return list.map(toConversationResponse);
    },

    createConversation: async (projectId, options?: CreateConversationOptions) => {
      await personaWrite;
      const payload: Record<string, unknown> = {};
      const modelId = options?.pinnedModelId ?? activeModelId();
      if (modelId) payload.pinned_model_id = modelId;
      if (options?.personaId) payload.persona_id = options.personaId;
      if (options?.modelPersonas) payload.model_personas = options.modelPersonas;
      const conv = await apiClient.post<ConversationWireResponse>(
        `${projectPath(projectId)}/conversations`,
        payload,
      );
      return toConversationResponse(conv);
    },

    getConversation: async (projectId, conversationId) => {
      const conv = await apiClient.get<ConversationWireResponse>(
        `${projectPath(projectId)}/conversations/${conversationId}`,
      );
      return toConversationResponse(conv);
    },

    updateConversation: async (projectId, conversationId, data: ConversationUpdatePayload) => {
      const patch: Record<string, unknown> = {};
      if (data.title !== undefined) patch.title = data.title;
      if (data.persona_id !== undefined) patch.persona_id = data.persona_id;
      if (data.model_personas !== undefined) patch.model_personas = data.model_personas;
      if (data.pinned_model_id !== undefined) patch.pinned_model_id = data.pinned_model_id;
      const write = apiClient.patch<ConversationWireResponse>(
        `${projectPath(projectId)}/conversations/${conversationId}`,
        patch,
      );
      if ('persona_id' in patch || 'model_personas' in patch || 'pinned_model_id' in patch) {
        personaWrite = write;
        void write.catch(() => undefined);
      }
      const conv = await write;
      return toConversationResponse(conv);
    },

    deleteConversation: async (projectId, conversationId) => {
      await apiClient.delete(
        `${projectPath(projectId)}/conversations/${conversationId}`,
      );
    },

    stopTurn: (projectId, conversationId, target) =>
      apiClient.post<{ turn_id: string; status: string }>(
        `${projectPath(projectId)}/conversations/${conversationId}/stop`, target,
      ),

    getTurns: async (projectId, conversationId) => {
      const turns = await apiClient.get<TurnWireResponse[]>(
        `${projectPath(projectId)}/conversations/${conversationId}/turns`,
      );
      return turns.map(toTurnResponse);
    },

    streamMessageRaw: async (projectId, conversationId, text, signal, idempotencyKey, scope) => {
      await personaWrite;
      if (signal?.aborted) throw new DOMException('Send context changed', 'AbortError');
      const path = `${projectPath(projectId)}/conversations/${conversationId}/messages/stream`;
      try {
        return await streamRequest(
          path,
          { text,
            ...(scope?.factGroupId ? {fact_group_id: scope.factGroupId} : {}),
            ...(scope?.modelFactGroups && Object.keys(scope.modelFactGroups).length ? {model_fact_groups: scope.modelFactGroups} : {}),
            ...(scope && 'expectedModelId' in scope ? {expected_model_id: scope.expectedModelId ?? null} : {}),
            ...(scope?.expectedModelPersonas ? {expected_model_personas: scope.expectedModelPersonas} : {}),
          },
          signal,
          // Bug-6596: forward the per-send idempotency key as the
          // Idempotency-Key header so the backend dedupes the turn reservation
          // across streaming retries (mirrors the frontend adapter). Backward-
          // compatible — omitted when the caller passes no key.
          idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
        );
      } catch (err) {
        // Bug-7388: SSE stream drops (server error, token expiry, rate limit,
        // network failure) must not be silently swallowed. The shared-ui
        // stream driver (sendMessageStream) reconnects/retries on this throw,
        // but unlike apiClient.request, streamRequest does not record the drop
        // in the plugin diagnostics log — so a support user copying diagnostics
        // saw no trace of why a long agent response "finished early". Log the
        // drop reason (HTTP status when available, else the error message)
        // before re-raising so reconnect/backoff behaviour is unchanged.
        if (err instanceof DOMException && err.name === "AbortError") {
          // User-initiated cancel — not a fault, do not log as an error.
          throw err;
        }
        if (err instanceof ApiError) {
          logError(`SSE stream drop on message send: HTTP ${err.status} — ${err.message}`);
        } else {
          const reason = err instanceof Error ? err.message : String(err);
          logError(`SSE stream drop on message send: ${reason}`);
        }
        throw err;
      }
    },

    submitFeedback: async (projectId, conversationId, turnId, vote) => {
      await apiClient.post(
        `${projectPath(projectId)}/conversations/${conversationId}/turns/${turnId}/feedback`,
        { vote },
      );
    },

    getSelectableModels: async (projectId, examples) => {
      const search = examples ? "?" + new URLSearchParams(examples) : "";
      try {
        return await apiClient.get<SelectableModel[]>(
          `${projectPath(projectId)}/selectable-models${search}`,
        );
      } catch {
        return [];
      }
    },
  };
}
