import type { ConversationResponse, ConversationUpdatePayload } from "./conversation";
import type { TurnResponse } from "./turn";
import type { ExampleSelection, SelectableModel } from "./config";

/** Optional current-turn choices, never persisted conversation grants. */
export interface AgentTurnScope {
  factGroupId?: string | null;
  modelFactGroups?: Record<string, string>;
  expectedModelId?: string | null;
  expectedModelPersonas?: Record<string, string>;
}

export type StopTarget =
  | { turn_id: string }
  | { idempotency_key: string; user_message?: string };

export interface CreateConversationOptions {
  personaId?: string | null;
  modelPersonas?: Record<string, string>;
  pinnedModelId?: string | null;
  modelId?: string | null;
}

export interface AgentChatAdapter {
  getConversations(projectId: string): Promise<ConversationResponse[]>;

  createConversation(
    projectId: string,
    options?: CreateConversationOptions,
  ): Promise<ConversationResponse>;

  getConversation(
    projectId: string,
    conversationId: string,
  ): Promise<ConversationResponse>;

  updateConversation(
    projectId: string,
    conversationId: string,
    data: ConversationUpdatePayload,
  ): Promise<ConversationResponse>;

  deleteConversation(
    projectId: string,
    conversationId: string,
  ): Promise<void>;

  /**
   * Stop a turn. A send key with no turn yet is reserved as a stopped turn
   * with ``user_message``, so the send never runs and Stop is final.
   */
  stopTurn?(
    projectId: string,
    conversationId: string,
    target: StopTarget,
  ): Promise<{ turn_id: string; status: string }>;

  getTurns(
    projectId: string,
    conversationId: string,
  ): Promise<TurnResponse[]>;

  // Bug-6521 — `idempotencyKey` is generated once per logical send (above the
  // retry loop) and forwarded as the `Idempotency-Key` header so the backend
  // dedupes the turn reservation across automatic retries. Optional so keyless
  // callers (and adapters that do not yet forward it) still compile.
  streamMessageRaw(
    projectId: string,
    conversationId: string,
    text: string,
    signal?: AbortSignal,
    idempotencyKey?: string,
    scope?: AgentTurnScope,
  ): Promise<Response>;

  getSelectableModels(projectId: string, examples?: ExampleSelection): Promise<SelectableModel[]>;
}
