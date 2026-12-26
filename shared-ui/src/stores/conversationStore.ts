import { create } from "zustand";

export interface ConversationState {
  selectionRevision: number;
  activeConversationId: string | null;
  isStreaming: boolean;
  pendingModelId: string | null;
  pendingPersonaId: string | null;

  setActiveConversation: (id: string | null) => void;
  startNewConversation: () => void;
  /** Full session teardown -- clears ALL state including pending model/persona.
   *  Use for logout / unauthorized / session-switch, NOT for "New conversation". */
  resetSession: () => void;
  setStreaming: (v: boolean) => void;
  setPendingModelId: (id: string | null) => void;
  setPendingPersonaId: (id: string | null) => void;
}

export const useConversationStore = create<ConversationState>((set) => ({
  selectionRevision: 0,
  activeConversationId: null,
  isStreaming: false,
  pendingModelId: null,
  pendingPersonaId: null,

  setActiveConversation: (id) => set((state) => ({ activeConversationId: id, selectionRevision: state.selectionRevision + 1 })),
  startNewConversation: () =>
    set((state) => ({
      selectionRevision: state.selectionRevision + 1,
      activeConversationId: null,
      isStreaming: false,
      // Bug-7735: preserve pendingModelId and pendingPersonaId so the
      // user's active persona and model selection survive "New conversation".
      // Callers that genuinely need to clear these (project/model switch,
      // logout) do so explicitly via setActivePersonaId(null) which triggers
      // the useEffect sync in ExcelChatShell, or use resetSession().
    })),
  resetSession: () =>
    set((state) => ({
      selectionRevision: state.selectionRevision + 1,
      activeConversationId: null,
      isStreaming: false,
      pendingModelId: null,
      pendingPersonaId: null,
    })),
  setStreaming: (v) => set({ isStreaming: v }),
  setPendingModelId: (id) => set((state) => ({
    pendingModelId: id,
    pendingPersonaId: state.pendingModelId === id ? state.pendingPersonaId : null,
  })),
  setPendingPersonaId: (id) => set({ pendingPersonaId: id }),
}));
