export interface ConversationResponse {
  id: string;
  project_id: string;
  title: string | null;
  pinned_at: string | null;
  started_at: string;
  last_active_at: string;
  deleted_at: string | null;
  persona_id: string | null;
  model_personas?: Record<string, string>;
  requires_persona_reselection?: boolean;
  pinned_model_id: string | null;
}

/** Older response records can carry created_at instead of the activity timestamps. */
export type ConversationWireResponse = Partial<ConversationResponse> & {
  id: string;
  created_at?: string;
};

export interface ConversationUpdatePayload {
  title?: string | null;
  pinned?: boolean;
  persona_id?: string | null;
  model_personas?: Record<string, string>;
  pinned_model_id?: string | null;
}
