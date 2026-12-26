import { QueryClientContext } from "@tanstack/react-query";
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { useConversationStore } from "../stores/conversationStore";
import type { AgentChatAdapter } from "../types/adapter";
import type { ConversationResponse } from "../types/conversation";
import type { TurnResponse } from "../types/turn";
import { refusalKey } from "../types/streaming";
import { waitForRetry } from "../streaming/messagesStream";

const bookmark = "tessallite.chat.pending";
// ``sendKey`` names a send whose turn id had not arrived yet.
type Bookmark = { projectId: string; conversationId: string; turnId?: string; sendKey?: string };
const identifier = /^[a-zA-Z0-9_-]{1,64}$/;

export function pendingTurn(turn: Pick<TurnResponse, "status" | "judge_pending" | "judge_verdict">) {
  return turn.status === "streaming" || turn.status === "judge_pending" ||
    (turn.status === "ok" && turn.judge_pending && !turn.judge_verdict);
}

export function pollDelay(attempt: number) {
  return Math.min(30_000, 2_000 * 2 ** Math.min(4, Math.floor(attempt / 2)));
}

export function connected() {
  return !document.hidden && navigator.onLine !== false;
}

export async function waitForTurnRead(attempt: number, signal: AbortSignal) {
  if (!await waitForRetry(pollDelay(attempt), signal)) return false;
  if (connected()) return true;
  return new Promise<boolean>((resolve) => {
    const resume = () => {
      if (!signal.aborted && !connected()) return;
      window.removeEventListener("online", resume);
      document.removeEventListener("visibilitychange", resume);
      signal.removeEventListener("abort", resume);
      resolve(!signal.aborted);
    };
    window.addEventListener("online", resume);
    document.addEventListener("visibilitychange", resume);
    signal.addEventListener("abort", resume);
    resume();
  });
}

// Save only identifiers on a page exit. No text, credentials or result data
// survive a reload. The host must authorize the conversation again.
export function useTurnRecovery(
  projectId: string,
  adapter: AgentChatAdapter,
  contextKey?: string,
  select?: (conversation: ConversationResponse) => void,
  initialConversationId?: string | null,
) {
  const queryClient = useContext(QueryClientContext);
  const revision = useConversationStore((state) => state.selectionRevision);
  const [saved, setSaved] = useState(() => {
    if (!queryClient) return null;
    try {
      const raw = sessionStorage.getItem(bookmark);
      const value: Bookmark | null = JSON.parse(raw ?? "null");
      // Only the initial link may select the bookmarked conversation before
      // authorization completes. Any further selection supersedes this send.
      const active = useConversationStore.getState().activeConversationId;
      const linkRevision = initialConversationId && initialConversationId === value?.conversationId
        ? revision + (active === null ? 1 : 0) : null;
      return value && typeof value.conversationId === "string" &&
        identifier.test(value.conversationId) &&
        (value.turnId === undefined || (typeof value.turnId === "string" && identifier.test(value.turnId))) &&
        (value.sendKey === undefined || (typeof value.sendKey === "string" && identifier.test(value.sendKey)))
        ? { ...value, revision, linkRevision, contextKey, raw, restored: false } : null;
    } catch {
      return null;
    }
  });
  // The store can publish selection before React commits the handoff.
  // Keep its exact revision so that update cannot consume its own bookmark.
  const restoredRevision = useRef<number | null>(null);
  const consume = useCallback(() => {
    if (!saved) return;
    try {
      if (sessionStorage.getItem(bookmark) === saved.raw) sessionStorage.removeItem(bookmark);
    } catch { /* storage disabled */ }
    setSaved((value) => value === saved ? null : value);
  }, [saved]);
  // Keep the in-flight read across the one expected URL selection.
  const activeId = useConversationStore((state) => state.activeConversationId);
  const linked = saved?.linkRevision === revision && activeId === saved.conversationId;
  const effectRevision = linked ? saved.revision : revision;
  useEffect(() => {
    if (!saved || !queryClient) return;
    const current = () => {
      const state = useConversationStore.getState();
      if (saved.projectId !== projectId || saved.contextKey !== contextKey) return false;
      if (state.activeConversationId === saved.conversationId) {
        return state.selectionRevision === (restoredRevision.current ?? saved.linkRevision);
      }
      return restoredRevision.current === null && state.activeConversationId === null &&
        state.selectionRevision === saved.revision;
    };
    if (!current()) return consume();
    if (restoredRevision.current !== null) return () => { if (!current()) consume(); };
    const controller = new AbortController();
    const restore = async () => {
      let attempt = 0;
      while (!controller.signal.aborted && current()) {
        if (connected()) {
          try {
            const rows = await adapter.getTurns(projectId, saved.conversationId);
            if (controller.signal.aborted || !current()) return;
            const turn = saved.turnId ? rows.find((row) => row.id === saved.turnId)
              : saved.sendKey ? rows.find((row) => row.idempotency_key === saved.sendKey) : undefined;
            // A send whose turn is not visible yet may still reserve it:
            // only its turn, or a definitive refusal, ends the wait.
            const waiting = !turn && !!saved.sendKey;
            if (turn || !saved.turnId) {
              // Every host restores only a conversation that is still
              // available; a host policy may then refuse it as well.
              const conversation = await adapter.getConversation(projectId, saved.conversationId);
              if (controller.signal.aborted || !current()) return;
              if (conversation.id === saved.conversationId && !conversation.deleted_at) {
                const queryKey = ["turns", projectId, saved.conversationId];
                if (turn) {
                  // Retire any older history read before selecting the conversation
                  // can start a fresh one. Recheck ownership after the await.
                  await queryClient.cancelQueries({ queryKey, exact: true });
                  if (controller.signal.aborted || !current()) return;
                }
                if (select) select(conversation);
                else if (useConversationStore.getState().activeConversationId !== saved.conversationId) {
                  useConversationStore.getState().setActiveConversation(saved.conversationId);
                }
                // The host may reject the selection. Only hand off to the
                // canvas history query after the host actually selected it.
                const state = useConversationStore.getState();
                if (state.activeConversationId !== saved.conversationId) break;
                if (turn) {
                  // The canvas can now keep polling even if its first refresh fails.
                  queryClient.setQueryData(queryKey, rows);
                } else if (waiting) {
                  restoredRevision.current = state.selectionRevision;
                  setSaved({ ...saved, restored: true, revision: state.selectionRevision });
                  return;
                }
              }
              break;
            }
            // An older snapshot cannot discharge an observed reservation.
          } catch (error) {
            if (refusalKey(error)) break;
          }
        }
        if (!await waitForTurnRead(attempt++, controller.signal)) return;
      }
      if (!controller.signal.aborted) consume();
    };
    void restore();
    return () => {
      controller.abort();
      // Sign-out can unmount the provider in the same render as resetSession.
      if (!current()) consume();
    };
  }, [adapter, projectId, queryClient, saved, effectRevision, contextKey, select, consume]);

  const recovery = saved?.restored && saved.sendKey && saved.revision === revision &&
    saved.projectId === projectId && saved.contextKey === contextKey
    ? { conversationId: saved.conversationId, sendKey: saved.sendKey, consume }
    : undefined;
  return { recovery, checkingLink: linked && !saved.restored };
}

export function useTurnBookmark(
  projectId: string, conversationId: string | null, turnId?: string, sendKey?: string,
) {
  useEffect(() => {
    const save = () => {
      const state = useConversationStore.getState();
      if (!conversationId || state.activeConversationId !== conversationId ||
          (!turnId && !state.isStreaming)) return;
      const saved: Bookmark = turnId ? { projectId, conversationId, turnId }
        : { projectId, conversationId, sendKey };
      try {
        sessionStorage.setItem(bookmark, JSON.stringify(saved));
      } catch { /* manual conversation selection remains available */ }
    };
    window.addEventListener("pagehide", save);
    return () => window.removeEventListener("pagehide", save);
  }, [projectId, conversationId, turnId, sendKey]);
}
