import { isCancelledError, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, Collapse, IconButton, Snackbar, Typography } from "@mui/material";
import { ExpandLess, ExpandMore } from "@mui/icons-material";
import { useState, useCallback, useRef, useEffect, useLayoutEffect } from "react";
import { useAutoScroll } from "../hooks/useAutoScroll";
import { useStreamStall } from "../hooks/useStreamStall";
import { useConversationStore } from "../stores/conversationStore";
import { useChatContext } from "../providers/ChatProvider";
import {
  sendMessageStream,
  newIdempotencyKey,
} from "../streaming/messagesStream";
import type { AgentTurnScope } from "../types/adapter";
import type { TurnResponse } from "../types/turn";
import type { CompoundStep } from "../types/streaming";
import { connected, pendingTurn, pollDelay, useTurnBookmark, waitForTurnRead } from "../hooks/useTurnRecovery";
import { refusalKey, resolveStreamErrorMessage, StreamError, streamRefusalKey, turnRefusalKey } from "../types/streaming";
import type { TraceVisibility } from "../types/config";
import { UserMessage } from "./UserMessage";
import { AssistantTurn } from "./AssistantTurn";
import { parseVisualArtifact } from "./VisualArtifactBlock";
import { ChatComposer } from "./ChatComposer";
import { EmptyChatState } from "./EmptyChatState";
import { ScrollToBottomButton } from "./ScrollToBottomButton";
import { LoadingSkeleton } from "./LoadingSkeleton";
import { ThinkingIndicator } from "./ThinkingIndicator";
import { InlineStepCard } from "./InlineStepCard";
import { formatThoughtText } from "../utils/thoughtText";

interface StreamingDraft {
  id: string;
  thought: string;
  narration: string;
  status: string;
  steps: CompoundStep[];
}

// Bug-8336 / Bug-13568 — what a send ends with is the status of its persisted
// turn, never the name of the event that reported it. A replay over a retried
// stream reports the stored row as `turn.completed` whatever its status, and a
// dropped stream is checked against the stored row.
//
// Final statuses are real outcomes the user sees rather than re-asks.
// `clarify` carries the agent's question and must not be asked again.
const FINAL_TURN_STATUSES = new Set([
  "ok",
  "error",
  "refused",
  "judge_blocked",
  "clarify",
  "cancelled",
]);
// The turn is still being answered, or is answered and waiting for its
// review: the send waits for it by reading the turns again.
const PENDING_TURN_STATUSES = new Set(["streaming", "judge_pending"]);
// Anything else, notably `interrupted`, is not an answer. The service was
// cut off while it worked, so the user gets the connection error and Retry.
//
// The send's turn has not been seen yet. A read taken before the reservation
// committed proves nothing, so the send keeps being followed by its key.
const UNOBSERVED = "unobserved";
interface StoppedDraft {
  id: string;
  question: string;
  narration: string;
  conversationId: string;
  pending: boolean;
}

function appendStep(
  steps: CompoundStep[],
  data: Record<string, unknown>,
): CompoundStep[] {
  const stepName =
    typeof data.step_name === "string" ? data.step_name : undefined;
  const rowCount =
    typeof data.rows_returned === "number" ? data.rows_returned : undefined;
  const previewRow =
    data.first_row &&
    typeof data.first_row === "object" &&
    Object.keys(data.first_row as object).length > 0
      ? (data.first_row as Record<string, unknown>)
      : undefined;
  return [
    ...steps,
    {
      step_number: steps.length + 1,
      title: stepName,
      status: "complete",
      row_count: rowCount,
      preview_row: previewRow,
    },
  ];
}

export interface ChatCanvasProps {
  /** Parent-owned authority transition gate. */
  disabled?: boolean;
  workingScope?: AgentTurnScope;
  workingContextKey?: string;
  visibility?: TraceVisibility;
  onFeedback?: (turnId: string, vote: "up" | "down") => void;
  feedbackEnabled?: boolean;
  onOpenTrace?: (turn: TurnResponse) => void;
  maxChars?: number;
  composerPlaceholder?: string;
  echartsTheme?: Record<string, unknown>;
  chartsCss?: string;
  headerSlot?: React.ReactNode;
  renderTurnActions?: (turn: TurnResponse, resultRows?: Record<string, unknown>[]) => React.ReactNode;
  /**
   * Take over the Visual panel's maximise, compact hosts only. Excel supplies
   * this so the control opens a real Office dialog window instead of an overlay
   * that cannot outgrow the task pane. Left undefined, the overlay stays.
   */
  onMaximizeVisual?: (turn: TurnResponse, resultRows?: Record<string, unknown>[]) => void;
  /** Opt-in compact task-pane presentation. Transport and state remain unchanged. */
  compact?: boolean;
  /** Optional host-owned notification surface. When supplied, no local Snackbar is rendered. */
  onNotify?: (
    message: string,
    severity: "error" | "warning" | "info" | "success",
    options?: { key?: string; actionLabel?: string; onAction?: () => void },
  ) => void;
  onResolveNotification?: (key: string) => void;
}

export const CHAT_NOTIFICATION_KEY = "shared-chat-error";

export function ChatCanvas({
  disabled = false,
  workingScope,
  workingContextKey,
  visibility,
  onFeedback,
  feedbackEnabled,
  onOpenTrace,
  maxChars,
  composerPlaceholder,
  echartsTheme,
  chartsCss,
  headerSlot,
  renderTurnActions,
  onMaximizeVisual,
  compact = false,
  onNotify,
  onResolveNotification,
}: ChatCanvasProps) {
  const { adapter, t, projectId, isEmbed, activeModelId, recovery, checkingLink } = useChatContext();
  const activeConversationId = useConversationStore(
    (s) => s.activeConversationId,
  );
  const isStreaming = useConversationStore((s) => s.isStreaming);
  const setStreaming = useConversationStore((s) => s.setStreaming);
  const setActiveConversation = useConversationStore(
    (s) => s.setActiveConversation,
  );
  const pendingModelId = useConversationStore((s) => s.pendingModelId);
  const pendingPersonaId = useConversationStore((s) => s.pendingPersonaId);
  const queryClient = useQueryClient();

  const [streamingDraft, setStreamingDraft] =
    useState<StreamingDraft | null>(null);
  // Bug-10076 — the draft object is replaced on every stream event, so it
  // doubles as the activity signal for the "still working" notice.
  const streamStalled = useStreamStall(streamingDraft, Boolean(streamingDraft));
  const [optimisticMessages, setOptimisticMessages] = useState<
    Array<{ text: string; id: string }>
  >([]);
  const [toast, setToast] = useState<string | null>(null);
  const [retryText, setRetryText] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  const [stopped, setStopped] = useState<StoppedDraft[]>([]);
  // A released answer frees the composer immediately. Keep its identity
  // independently of later sends until authorized history takes over.
  const [releasedIds, setReleasedIds] = useState<string[]>([]);
  const sendKey = useRef("");
  const [composerKey, setComposerKey] = useState(0);
  const [prefillText, setPrefillText] = useState("");
  const exampleModel = useRef<string | null>(null);
  const replaceDraft = useCallback((text: string, model: string | null = null) => {
    exampleModel.current = model;
    setPrefillText(text);
    setComposerKey((k) => k + 1);
  }, []);
  const markEdited = useCallback(() => {
    exampleModel.current = null;
    setPrefillText("");
  }, []);
  const clearExample = useCallback((model?: string | null) => {
    if (exampleModel.current && exampleModel.current !== model) replaceDraft("");
  }, [replaceDraft]);
  const [streamThoughtOpen, setStreamThoughtOpen] = useState(false);
  const resultSamplesRef = useRef<Map<string, Record<string, unknown>[]>>(
    new Map(),
  );
  const sendGenerationRef = useRef(0);
  const activeSendRef = useRef<{
    generation: number;
    controller: AbortController;
    onRefusal?: (key: string) => void;
  } | null>(null);
  const retrySendRef = useRef<(() => boolean) | null>(null);
  // A send whose outcome is unknown is retried with its own key, so the
  // service runs it at most once.
  const retryKeyRef = useRef<string | null>(null);
  const clearNotification = useCallback(() => {
    setToast(null);
    onResolveNotification?.(CHAT_NOTIFICATION_KEY);
  }, [onResolveNotification]);
  const publishError = useCallback((message: string, retry?: string, retryKey?: string) => {
    setRetryText(retry ?? null);
    retryKeyRef.current = retry ? retryKey ?? null : null;
    if (!onNotify) {
      setToast(message);
      return;
    }
    setToast(null);
    const generation = sendGenerationRef.current;
    const notify = () => onNotify(message, "error", {
      key: CHAT_NOTIFICATION_KEY,
      actionLabel: retry ? t("chat.retry") : undefined,
      onAction: retry ? () => {
        if (generation !== sendGenerationRef.current) return;
        // The host dismisses the notification before invoking its action.
        if (!retrySendRef.current?.()) notify();
      } : undefined,
    });
    notify();
  }, [onNotify, t]);
  const sendConversation = useRef(activeConversationId);
  useEffect(() => {
    if (sendConversation.current === activeConversationId) return;
    sendConversation.current = activeConversationId;
    setReleasedIds([]);
    setStopped((prev) => prev.filter((draft) => !draft.pending));
    activeSendRef.current?.controller.abort();
    activeSendRef.current = null;
    sendGenerationRef.current += 1;
    setStreamingDraft(null);
    setStreaming(false);
    setStopping(false);
    setOptimisticMessages([]);
    setRetryText(null);
    replaceDraft("");
    clearNotification();
  }, [activeConversationId, clearNotification, replaceDraft, setStreaming]);

  // A temporary send lock does not change the authority of a running turn.
  const scopeKey = JSON.stringify([workingContextKey, workingScope]);
  useLayoutEffect(() => {
    clearExample();
  }, [projectId, activeConversationId, activeModelId, scopeKey, clearExample]);

  const currentContextRef = useRef({
    projectId,
    modelId: activeModelId ?? null,
    scopeKey,
  });
  currentContextRef.current = {
    projectId,
    modelId: activeModelId ?? null,
    scopeKey,
  };
  const previousContextRef = useRef({
    projectId,
    modelId: activeModelId ?? null,
    scopeKey,
  });

  // Cancel send-related history reads before clearing the send owner.
  // Host initialization can change scope during an unrelated initial read.
  useEffect(() => () => {
    if (activeConversationId && activeSendRef.current) {
      void queryClient.cancelQueries({ queryKey: ["turns", projectId, activeConversationId], exact: true });
    }
  }, [queryClient, projectId, activeConversationId, activeModelId, scopeKey]);

  useEffect(() => () => {
    // Leaving chat (including sign-out) ends the send lifecycle. Late creation
    // and stream callbacks must not restore the previous session's context.
    activeSendRef.current?.controller.abort();
    activeSendRef.current = null;
    sendGenerationRef.current += 1;
    useConversationStore.getState().setStreaming(false);
  }, []);

  useEffect(() => {
    const modelId = activeModelId ?? null;
    const previous = previousContextRef.current;
    if (previous.projectId !== projectId || previous.modelId !== modelId || previous.scopeKey !== scopeKey) {
      activeSendRef.current?.controller.abort();
      activeSendRef.current = null;
      sendGenerationRef.current += 1;
      setStreamingDraft(null);
      setStreaming(false);
      setStopping(false);
      setStopped([]);
      setReleasedIds([]);
      setOptimisticMessages([]);
      setRetryText(null);
      clearNotification();
    }
    previousContextRef.current = { projectId, modelId, scopeKey };
  }, [activeModelId, clearNotification, projectId, scopeKey, setStreaming]);

  useEffect(() => () => {
    onResolveNotification?.(CHAT_NOTIFICATION_KEY);
  }, [onResolveNotification]);

  const { containerRef, scrollToBottom, showScrollButton } = useAutoScroll([
    optimisticMessages,
    streamingDraft,
  ]);

  const {
    data: turns = [],
    isSuccess: turnsLoaded,
    error: turnsError,
    isLoading,
  } = useQuery<TurnResponse[]>({
    queryKey: ["turns", projectId, activeConversationId],
    queryFn: () => adapter.getTurns(projectId, activeConversationId!),
    enabled: !!projectId && !!activeConversationId && !checkingLink,
    staleTime: 0,
    refetchInterval: (query) => {
      if (!connected() || refusalKey(query.state.error)) return false;
      if (!recovery && !releasedIds.length && !query.state.data?.some((turn) =>
        pendingTurn(turn) && (!isStreaming || turn.id !== streamingDraft?.id))) return false;
      return pollDelay(query.state.dataUpdateCount + query.state.errorUpdateCount - 1);
    },
  });

  useEffect(() => {
    if (!recovery || stopping) return;
    const refusal = refusalKey(turnsError);
    if (refusal) publishError(t(refusal));
    if (refusal || turns.some((turn) => turn.idempotency_key === recovery.sendKey)) {
      recovery.consume();
    }
  }, [recovery, stopping, turns, turnsError, publishError, t]);
  useEffect(() => {
    if (!releasedIds.length) return;
    setReleasedIds((ids) => {
      const missing = ids.filter((id) =>
        !turns.some((turn) => turn.id === id && turn.status !== "streaming"));
      return missing.length === ids.length ? ids : missing;
    });
  }, [releasedIds, turns]);

  const running = [...turns].reverse().find((turn) => turn.status === "streaming" &&
    !releasedIds.includes(turn.id) && !stopped.some((item) => item.id === turn.id));
  const canSend = Boolean(projectId) && !isStreaming && !disabled && !stopping && !recovery && !running;
  const unreserved = !!streamingDraft && streamingDraft.id === sendKey.current;
  useTurnBookmark(
    projectId,
    activeConversationId,
    unreserved || recovery ? undefined : streamingDraft?.id ?? releasedIds[0] ?? turns.find(pendingTurn)?.id,
    unreserved ? sendKey.current : undefined,
  );

  const handleSend = useCallback(
    async (original: string, resendKey?: string) => {
      const text = original.trim();
      if (!canSend) return;
      setStreaming(true);
      markEdited();
      clearNotification();

      // Bug-9805 / Bug-9826: one generation owns the complete send lifecycle.
      // It aborts the transport when superseded and remains the final authority
      // for every callback, including reconciliation and title persistence.
      activeSendRef.current?.controller.abort();
      const generation = sendGenerationRef.current + 1;
      sendGenerationRef.current = generation;
      const controller = new AbortController();
      const send: NonNullable<typeof activeSendRef.current> = { generation, controller };
      activeSendRef.current = send;
      let streamFinished = false;
      const sendProjectId = projectId;
      const sendModelId = activeModelId ?? null;
      const sendScopeKey = scopeKey;
      const turnScope = workingScope ? JSON.parse(JSON.stringify(workingScope)) as AgentTurnScope : undefined;
      let convId = activeConversationId;
      const isSendCurrent = () =>
        sendGenerationRef.current === generation &&
        useConversationStore.getState().activeConversationId === convId &&
        currentContextRef.current.projectId === sendProjectId &&
        currentContextRef.current.modelId === sendModelId &&
        currentContextRef.current.scopeKey === sendScopeKey &&
        !controller.signal.aborted;
      const isCallbackCurrent = () => isSendCurrent() && !streamFinished;
      const finishSend = () => {
        streamFinished = true;
      };

      // Bug-6521 — one idempotency key per logical send, generated ABOVE the
      // retry loop and captured in the fetchStream closure so every automatic
      // retry re-sends the SAME key and the backend dedupes the turn.
      const idempotencyKey = resendKey ?? newIdempotencyKey();
      sendKey.current = idempotencyKey;
      const optimisticId = idempotencyKey;
      setOptimisticMessages((prev) => [...prev, { text, id: optimisticId }]);
      setRetryText(null);

      let narration = "";
      let startedTurnId: string | null = null;
      let releasedTurnId: string | null = null;

      let createdConversation = false;
      const titleCandidate = text.trim().replace(/\s+/g, " ").slice(0, 80);

      if (!convId) {
        try {
          const conv = await adapter.createConversation(projectId, {
            pinnedModelId: pendingModelId,
            personaId: pendingPersonaId,
            ...(turnScope?.expectedModelPersonas !== undefined
              ? { modelPersonas: turnScope.expectedModelPersonas }
              : {}),
          });
          if (!isSendCurrent()) return;
          convId = conv.id;
          createdConversation = true;
          sendConversation.current = convId;
          setActiveConversation(convId);
        } catch (error) {
          if (!isSendCurrent()) return;
          setStreaming(false);
          const refusal = refusalKey(error);
          publishError(t(refusal ?? "chat.createConversationFailed"), refusal ? undefined : text);
          replaceDraft(original);
          setOptimisticMessages((prev) =>
            prev.filter((m) => m.id !== optimisticId),
          );
          finishSend();
          return;
        }
      }

      // Persist the auto-derived conversation title once a terminal turn has
      // landed. Every post-await mutation checks this send generation first.
      async function finalizeCreatedConversationTitle() {
        if (isEmbed || !createdConversation || !projectId || !convId || !titleCandidate)
          return;
        if (!isSendCurrent()) return;
        try {
          await adapter.updateConversation(projectId, convId, {
            title: titleCandidate,
          });
          if (!isSendCurrent()) return;
          queryClient.invalidateQueries({
            queryKey: ["conversations", projectId],
          });
        } catch {
          if (isSendCurrent()) publishError(t("chat.titleSaveFailed"));
        }
      }

      async function finalizeCompletedTurn(refreshHistory = true) {
        if (!isSendCurrent()) return;
        if (refreshHistory) {
          let loaded = true;
          try {
            // An earlier history read may predate the reservation.
            await queryClient.cancelQueries({ queryKey: ["turns", sendProjectId, convId] });
            if (!isSendCurrent()) return;
            await queryClient.fetchQuery({
              queryKey: ["turns", sendProjectId, convId],
              queryFn: () => adapter.getTurns(sendProjectId, convId!),
              staleTime: 0,
            });
          } catch (error) {
            loaded = isCancelledError(error);
          }
          if (!isSendCurrent()) return;
          if (!loaded && !releasedTurnId) publishError(t("chat.connectionError"));
        }
        if (!isSendCurrent()) return;
        await finalizeCreatedConversationTitle();
        if (isSendCurrent()) void queryClient.invalidateQueries({ queryKey: ["conversations", projectId] });
      }

      // The turn this send reserved: by its id once the service named it,
      // otherwise by the send key, which no other send shares.
      function findSendTurn(list: TurnResponse[] | undefined) {
        return list?.find((turn) =>
          (startedTurnId !== null && turn.id === startedTurnId) ||
          turn.idempotency_key === idempotencyKey);
      }

      function observe(turnId: string) {
        startedTurnId = turnId;
        setStreamingDraft((draft) =>
          draft?.id === optimisticId && isSendCurrent() ? { ...draft, id: turnId } : draft,
        );
      }

      const turnsKey = ["turns", sendProjectId, convId];
      let beforeRead: TurnResponse[] | undefined;
      function readRecoveryTurns() {
        // Each poll can see votes saved since the preceding read.
        beforeRead = queryClient.getQueryData<TurnResponse[]>(turnsKey);
        return adapter.getTurns(sendProjectId, convId!);
      }

      // End the send from its persisted turn. A pending or not yet observed
      // turn is read again until it is final; the draft stays on screen
      // meanwhile and Stop ends the wait for good. A turn the service
      // refused ends like a refusal however it was received.
      async function settleFromTurnStatus(
        initialStatus: string | undefined,
        failureMessage: string,
        initialTurns?: TurnResponse[],
        retry = true,
        receivedHttpError = false,
      ) {
        let status = initialStatus;
        let turns = initialTurns;
        let turn = findSendTurn(turns);
        let unconfirmed = false;
        let attempt = 0;
        while (status !== undefined && (status === UNOBSERVED || PENDING_TURN_STATUSES.has(status))) {
          if (status === UNOBSERVED && !unconfirmed) {
            unconfirmed = true;
            publishError(t("chat.sendUnconfirmed"));
          }
          const waited = await waitForTurnRead(attempt++, controller.signal);
          if (!waited || !isSendCurrent()) return;
          try {
            const read = await readRecoveryTurns();
            if (!isSendCurrent()) return;
            const found = findSendTurn(read);
            if (found) {
              turns = read;
              turn = found;
              status = found.status;
              observe(found.id);
              if (unconfirmed) {
                unconfirmed = false;
                clearNotification();
              }
            } else if (receivedHttpError && !startedTurnId) {
              // Only an authoritative miss after an HTTP response permits Retry.
              status = undefined;
            }
          } catch (error) {
            if (!isSendCurrent()) return;
            const refusal = refusalKey(error);
            if (refusal) {
              failureMessage = t(refusal);
              retry = false;
              status = undefined;
              turn = undefined;
            }
            // A transient failure keeps the last status.
          }
          if (!isSendCurrent()) return;
        }
        if (!isSendCurrent()) return;
        const refused = turn && status === turn.status ? turnRefusalKey(turn) : undefined;
        if (refused) {
          failureMessage = t(refused);
          retry = false;
        }
        const final = !refused && status !== undefined && FINAL_TURN_STATUSES.has(status);
        if (status === "cancelled" && !turns) {
          // Replay confirms Stop even if history is temporarily unreachable.
          // Load the saved row before replacing the visible question and text.
          try {
            const rows = await readRecoveryTurns();
            if (!isSendCurrent()) return;
            const stoppedTurn = findSendTurn(rows);
            if (stoppedTurn?.status === "cancelled") {
              startedTurnId = stoppedTurn.id;
              turns = rows;
            }
          } catch (error) {
            const key = refusalKey(error);
            if (key && isSendCurrent()) publishError(t(key));
          }
          if (!isSendCurrent()) return;
        }
        let votesChanged = false;
        if ((final || refused) && turns) {
          // Show the final turn from the read that found it before the
          // draft is removed.
          await queryClient.cancelQueries({ queryKey: turnsKey });
          if (!isSendCurrent()) return;
          // Keep the answer even if a follow-up read fails. Only a vote
          // changed during this read has ambiguous ordering. In that case
          // read again through the cancellable turns query after displaying it.
          const recovered = turns;
          queryClient.setQueryData<TurnResponse[]>(turnsKey, (current) => {
            if (!current || current === beforeRead) return recovered;
            const prior = new Map(beforeRead?.map((row) => [row.id, row.user_feedback]));
            const changed = new Map(current
              .filter((row) => row.user_feedback && row.user_feedback !== prior.get(row.id))
              .map((row) => [row.id, row.user_feedback]));
            votesChanged = changed.size > 0;
            return recovered.map((row) => changed.has(row.id)
              ? { ...row, user_feedback: changed.get(row.id)! } : row);
          });
        }
        if (status === "cancelled" && startedTurnId && convId) {
          const draft = { id: startedTurnId, question: text, conversationId: convId, narration, pending: false };
          setStopped((prev) => [...prev, draft]);
        }
        if (releasedTurnId) {
          const id = releasedTurnId;
          setReleasedIds((ids) => [...ids, id]);
        }
        setStreamingDraft(null);
        setStreaming(false);

        setOptimisticMessages((prev) =>
          prev.filter((m) => m.id !== optimisticId),
        );
        if (final) {
          await finalizeCompletedTurn(votesChanged || (!turns && status !== "cancelled"));
          return;
        }
        publishError(failureMessage, retry ? text : undefined, receivedHttpError && !startedTurnId ? idempotencyKey : undefined);
        replaceDraft(original);
        if (refused) void queryClient.invalidateQueries({ queryKey: ["conversations", projectId] });
      }

      if (!isSendCurrent()) return;
      setStreamThoughtOpen(false);
      setStreamingDraft({
        id: optimisticId,
        thought: "",
        narration: "",
        status: "streaming",
        steps: [],
      });
      const reconcile = async (err: Error) => {
        if (!isCallbackCurrent()) return;
        finishSend();
        const refusal = refusalKey(err);
        if (refusal) {
          await settleFromTurnStatus(undefined, t(refusal), undefined, false);
          return;
        }
        let rows: TurnResponse[] | undefined;
        if (!connected() && !await waitForTurnRead(0, controller.signal)) return;
        if (!isSendCurrent()) return;
        try {
          rows = await readRecoveryTurns();
        } catch (error) {
          if (!isSendCurrent()) return;
          const key = refusalKey(error);
          if (key) {
            await settleFromTurnStatus(undefined, t(key), undefined, false);
            return;
          }
          // A known reservation survives a transient read failure.
        }
        if (!isSendCurrent()) return;
        const found = findSendTurn(rows);
        if (found) observe(found.id);
        // The service answered the send with an error and no turn shows its
        // key: the send ends, and Retry repeats it with the same key, which
        // the service runs at most once. A lost connection keeps following.
        const receivedHttpError = err instanceof StreamError && err.code === "http_error";
        await settleFromTurnStatus(
          found?.status ?? (startedTurnId ? "streaming" : receivedHttpError && rows ? undefined : UNOBSERVED),
          resolveStreamErrorMessage(err, t),
          found ? rows : undefined,
          true,
          receivedHttpError,
        );
      };

      const fetchStream = async () => {
        // Stop can still receive a preflight refusal from the original POST,
        // but must never start another POST while waiting for the reservation.
        if (!isSendCurrent()) throw new DOMException("Send ended", "AbortError");
        return adapter.streamMessageRaw(
          projectId,
          convId!,
          text,
          controller.signal,
          idempotencyKey,
          ...(turnScope ? [turnScope] : []),
        );
      };

      sendMessageStream(
        fetchStream,
        {
          onEvent: (eventName, data) => {
            const refusal = streamRefusalKey(eventName, data);
            if (refusal && send.onRefusal) return send.onRefusal(refusal);
            if (!isCallbackCurrent()) return;
            if (refusal) {
              finishSend();
              void settleFromTurnStatus(undefined, t(refusal), undefined, false);
              if (typeof data.turn_id === "string") {
                // A history request started before reservation must not win.
                const queryKey = ["turns", sendProjectId, convId];
                void queryClient.cancelQueries({ queryKey }).then(() => {
                  if (isSendCurrent()) return queryClient.invalidateQueries({ queryKey });
                });
              }
              return;
            }
            switch (eventName) {
              case "turn.started":
                if (typeof data.turn_id === "string" && data.turn_id) {
                  observe(data.turn_id);
                }
                break;
              case "thought.delta":
                setStreamingDraft((d) =>
                  d
                    ? {
                        ...d,
                        thought: d.thought + ((data.text as string) || ""),
                      }
                    : d,
                );
                break;
              case "narration.delta": {
                narration += (data.text as string) || "";
                const partial = narration;
                setStreamingDraft((d) => d ? { ...d, narration: partial } : d);
                break;
              }
              case "compound.step":
              case "recipe.step":
                setStreamingDraft((d) =>
                  d ? { ...d, steps: appendStep(d.steps, data) } : d,
                );
                break;
              case "turn.completed": {
                const turnId = data.turn_id as string | undefined;
                const sample = data.result_sample as
                  | Record<string, unknown>[]
                  | undefined;
                if (turnId && sample && sample.length > 0) {
                  resultSamplesRef.current.set(turnId, sample);
                }
                if (turnId) startedTurnId = turnId;
                const status =
                  typeof data.status === "string" ? data.status : "ok";
                if (status === "ok" && pendingTurn({
                  status,
                  judge_pending: data.judge_pending === true,
                  judge_verdict: typeof data.judge_verdict === "string" ? data.judge_verdict : null,
                })) releasedTurnId = startedTurnId;
                finishSend();
                // Replay and polling share the same durable outcomes.
                void settleFromTurnStatus(status, t("stream.error.networkError"));
                break;
              }
              case "turn.blocked":
                setStreamingDraft(null);
                setStreaming(false);

                setOptimisticMessages((prev) =>
                  prev.filter((m) => m.id !== optimisticId),
                );
                finishSend();
                void finalizeCompletedTurn();
                break;
              case "turn.error":
                // The proxy reports upstream HTTP responses and lost fallback
                // responses as SSE events rather than fetch errors.
                if (data.reason === "upstream_error") {
                  void reconcile(new StreamError("http_error", t("stream.error.httpError")));
                  break;
                }
                if (["incomplete_stream", "connection_lost", "stream_timeout", "stream_error", "fallback_error"].includes(String(data.reason))) {
                  void reconcile(new Error());
                  break;
                }
                setStreamingDraft(null);
                setStreaming(false);

                publishError(
                  typeof data.detail === "string" && data.detail.trim()
                    ? data.detail
                    : t("chat.requestError"),
                  text,
                );
                replaceDraft(original);
                setOptimisticMessages((prev) =>
                  prev.filter((m) => m.id !== optimisticId),
                );
                finishSend();
                if (typeof data.turn_id === "string" && isSendCurrent()) {
                  void finalizeCompletedTurn();
                }
                break;
            }
          },
          onError: (error) => {
            const refusal = refusalKey(error);
            if (refusal && send.onRefusal) return send.onRefusal(refusal);
            void reconcile(error);
          },
          onComplete: () => {
            if (!isCallbackCurrent()) return;
            setStreamingDraft(null);
            setStreaming(false);

            finishSend();
          },
        },
        { signal: controller.signal, isCurrent: () => isSendCurrent() || !!send.onRefusal },
      );
    },
    [
      projectId,
      activeModelId,
      canSend,
      markEdited,
      replaceDraft,
      scopeKey,
      workingScope,
      isEmbed,
      activeConversationId,
      pendingModelId,
      pendingPersonaId,
      adapter,
      t,
      setActiveConversation,
      setStreaming,
      queryClient,
      clearNotification,
      publishError,
    ],
  );

  const handleRetry = () => {
    // The store changes at once; `canSend` belongs to the last render.
    if (!retryText || !canSend || useConversationStore.getState().isStreaming) return false;
    void handleSend(retryText, retryKeyRef.current ?? undefined);
    return true;
  };
  retrySendRef.current = handleRetry;

  const sendFromComposer = (text: string) => {
    if (!canSend) return false;
    void handleSend(text);
    return true;
  };

  const handleAbort = async () => {
    const conversationId = activeConversationId;
    if (stopping || useConversationStore.getState().activeConversationId !== conversationId ||
        (recovery && recovery.conversationId !== conversationId)) return;
    const generation = ++sendGenerationRef.current;
    const original = activeSendRef.current;
    const stopController = new AbortController();
    activeSendRef.current = { generation, controller: stopController };
    setStreamingDraft(null);
    setStreaming(false);
    setOptimisticMessages([]);
    clearNotification();
    const question = recovery ? "" : optimisticMessages[0]?.text ?? running?.user_message ?? "";
    if (!conversationId || (!question && !recovery && !running)) {
      original?.controller.abort();
      if (question) {
        replaceDraft(question);
      }
      return;
    }
    const id = recovery?.sendKey ?? streamingDraft?.id ?? running?.id ?? sendKey.current;
    const draft = { id, question, conversationId, narration: streamingDraft?.narration ?? "", pending: true };
    setStopping(true);
    setStopped((prev) => [...prev, draft]);
    const current = () => !stopController.signal.aborted && sendGenerationRef.current === generation &&
      useConversationStore.getState().activeConversationId === conversationId;
    let unconfirmed = false;
    const finish = (cancelledId?: string, failure?: string) => {
      if (!current()) return;
      stopController.abort();
      recovery?.consume();
      setStopped((prev) => prev.flatMap((item) => item !== draft ? [item] :
        cancelledId ? [{ ...item, id: cancelledId, pending: false }] : []));
      if (failure) {
        publishError(t(failure));
        replaceDraft(question);
      } else if (unconfirmed) {
        clearNotification();
      }
      setStopping(false);
      void queryClient.invalidateQueries({ queryKey: ["turns", projectId, conversationId] });
      void queryClient.invalidateQueries({ queryKey: ["conversations", projectId] });
    };
    // A send without a turn yet is stopped by its key: the service reserves
    // the key as a stopped turn, so the send never runs and Stop is final.
    const target = recovery ? { idempotency_key: recovery.sendKey }
      : id === sendKey.current ? { idempotency_key: id, user_message: question }
      : { turn_id: id };
    if (original && "idempotency_key" in target) {
      original.onRefusal = (key) => finish(undefined, key);
      stopController.signal.addEventListener("abort", () => original.controller.abort(), { once: true });
    } else {
      original?.controller.abort();
    }
    if (!adapter.stopTurn) return finish(undefined, "turn.stopFailed");
    let attempt = 0;
    while (current()) {
      if (connected()) {
        try {
          const result = await adapter.stopTurn(projectId, conversationId, target);
          return finish(result.status === "cancelled" ? result.turn_id : undefined);
        } catch (error) {
          if (!current()) return;
          const key = refusalKey(error);
          if (key) return finish(undefined, key);
          // The Stop request did not reach the service. It is repeated, and
          // the user is told the stop is not confirmed yet.
          if (!unconfirmed) {
            unconfirmed = true;
            publishError(t("turn.stopUnconfirmed"));
          }
        }
      }
      if (!await waitForTurnRead(attempt++, stopController.signal)) return;
    }
  };

  const emptyState = (
    <EmptyChatState compact={compact} workingScope={workingScope} workingContextKey={workingContextKey}
      onModelChange={clearExample} onSelectExample={disabled ? undefined : replaceDraft} />
  );

  const notice = (
    <Snackbar
      open={!onNotify && !!toast}
      autoHideDuration={retryText ? null : 6000}
      onClose={(_, reason) => { if (reason !== "clickaway") clearNotification(); }}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
    >
      <Alert
        severity="error"
        onClose={clearNotification}
        variant="filled"
        sx={compact ? { fontSize: 11, borderRadius: 0.5 } : undefined}
      >
        {retryText && (
          <Button
            color="inherit"
            size="small"
            disabled={!canSend}
            onClick={handleRetry}
            sx={{ mr: 1 }}
            aria-label={t("chat.retryAria")}
          >
            {t("chat.retry")}
          </Button>
        )}
        {toast}
      </Alert>
    </Snackbar>
  );

  // Read history after the link has been checked so a pre-reservation
  // snapshot cannot hide a turn observed during authorization.
  if (checkingLink) return <LoadingSkeleton compact={compact} />;

  if (!activeConversationId && optimisticMessages.length === 0) {
    return (
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        {headerSlot}
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
          {emptyState}
        </Box>
        <ChatComposer
          key={composerKey}
          initialText={prefillText}
          onEdit={markEdited}
          onSend={sendFromComposer}
          onAbort={handleAbort}
          isStreaming={isStreaming || !!running || (!!recovery && !stopping)}
          disabled={disabled || stopping}
          maxChars={maxChars}
          placeholder={composerPlaceholder}
          compact={compact}
        />
        {notice}
      </Box>
    );
  }

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        position: "relative",
      }}
      role="region"
      aria-label={t("chat.chatAria")}
    >
      {headerSlot}
      <Box
        ref={containerRef}
        role="log"
        aria-label={t("chat.conversationAria")}
        aria-live="polite"
        sx={{
          flex: 1,
          ...(compact ? { minHeight: 0 } : {}),
          overflow: "auto",
          px: compact ? 1.25 : 2,
          py: compact ? 1 : 2,
          maxWidth: compact ? "none" : 960,
          mx: compact ? 0 : "auto",
          width: "100%",
        }}
      >
        {recovery && !stopping && <Typography role="status">{t("chat.sendUnconfirmed")}</Typography>}
        {releasedIds.length > 0 && turnsError && (
          <Typography role="status">{t(refusalKey(turnsError) ?? "chat.connectionError")}</Typography>
        )}
        {isLoading && activeConversationId && <LoadingSkeleton compact={compact} />}

        {turnsLoaded && turns.length === 0 && stopped.length === 0 && !isStreaming && optimisticMessages.length === 0 && emptyState}
        {turns.map((turn) => {
          const partial = stopped.find((item) => item.id === turn.id && item.conversationId === activeConversationId);
          if (turn.status === "streaming" && (partial || streamingDraft?.id === turn.id ||
            (!!streamingDraft && turn.idempotency_key === streamingDraft.id))) return null;
          if (turn.status === "judge_pending") return (
            <Box key={turn.id}>
              <UserMessage text={turn.user_message} compact={compact} />
              <Typography role="status">{t("judge.evaluating")}</Typography>
            </Box>
          );
          if (turn.status === "cancelled" || turn.status === "streaming") {
            // Stop by key after a reload can reserve a turn without the question.
            const question = turn.user_message || partial?.question;
            return (
              <Box key={turn.id}>
                {question && <UserMessage text={question} compact={compact} />}
                {turn.status === "streaming" ? <ThinkingIndicator compact={compact} stalled={false} /> : (
                  <>
                    <Typography sx={{ whiteSpace: "pre-wrap" }}>{partial?.narration}</Typography>
                    <Typography role="status">{t("turn.stopped")}</Typography>
                  </>
                )}
              </Box>
            );
          }
          const cachedRows = resultSamplesRef.current.get(turn.id);
          const sampleRows = turn.query_result_sample ?? undefined;
          const artifactRows = parseVisualArtifact(turn.rendered_output)?.rows;
          const rows = turn.status === "judge_blocked" ? undefined :
            (cachedRows && cachedRows.length > 0 ? cachedRows : undefined) ??
            (sampleRows && sampleRows.length > 0 ? sampleRows : undefined) ??
            artifactRows;
          return (
            <Box key={turn.id}>
              <UserMessage text={turn.user_message} compact={compact} />
              <AssistantTurn
                turn={turn}
                resultRows={rows}
                visibility={visibility}
                onRephrase={replaceDraft}
                onResend={(prompt) => handleSend(prompt)}
                actionsDisabled={!canSend}
                onFeedback={
                  onFeedback
                    ? (vote) => onFeedback(turn.id, vote)
                    : undefined
                }
                feedbackEnabled={feedbackEnabled}
                onOpenTrace={
                  onOpenTrace ? () => onOpenTrace(turn) : undefined
                }
                echartsTheme={echartsTheme}
                chartsCss={chartsCss}
                compact={compact}
                turnActions={compact ? renderTurnActions?.(turn, rows) : undefined}
                onMaximizeVisual={
                  compact && onMaximizeVisual
                    ? () => onMaximizeVisual(turn, rows)
                    : undefined
                }
              />
              {!compact && renderTurnActions?.(turn, rows)}
            </Box>
          );
        })}

        {stopped.filter((item) => item.conversationId === activeConversationId &&
          !turns.some((turn) => turn.id === item.id && turn.status !== "streaming")).map((item) => (
          <Box key={item.id}>
            {item.question && <UserMessage text={item.question} compact={compact} />}
            <Typography sx={{ whiteSpace: "pre-wrap" }}>{item.narration}</Typography>
            <Typography role="status">{t(item.pending ? "turn.stopping" : "turn.stopped")}</Typography>
          </Box>
        ))}

        {optimisticMessages
          .filter(() => !turns.some((turn) => turn.id === streamingDraft?.id && turn.status !== "streaming"))
          .map((m) => (
            <UserMessage key={m.id} text={m.text} compact={compact} />
          ))}

        {streamingDraft && (
          <Box sx={{ mb: compact ? 1 : 2 }}>
            <Box
              sx={{
                p: compact ? 0 : 2,
                border: 1,
                borderColor: "divider",
                borderRadius: compact ? 0.5 : 2,
                bgcolor: "background.paper",
              }}
            >
              {/* Bug-7376/7545: gate the streaming thought panel on
                  visibility.showThoughtProcess so the server config controls
                  whether thought-process is visible, matching TraceDrawer behaviour. */}
              {streamingDraft.thought && visibility?.showThoughtProcess !== false && (
                <Box
                  sx={{
                    mb: compact ? 0.5 : 1,
                    p: compact ? 0.5 : 0.75,
                    bgcolor: "action.hover",
                    borderRadius: 1,
                  }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      gap: 0.5,
                      minHeight: compact ? 22 : undefined,
                    }}
                  >
                    <IconButton
                      size="small"
                      onClick={() => setStreamThoughtOpen((v) => !v)}
                      aria-label={streamThoughtOpen ? t("chat.collapseThought") : t("chat.expandThought")}
                      sx={{
                        p: compact ? 0.125 : 0.25,
                        ...(compact ? { width: 18, height: 18 } : {}),
                      }}
                    >
                      {streamThoughtOpen ? (
                        <ExpandLess fontSize="small" />
                      ) : (
                        <ExpandMore fontSize="small" />
                      )}
                    </IconButton>
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      fontWeight={650}
                      sx={compact ? { fontSize: 10 } : undefined}
                    >
                      {t("turn.thinking")}
                    </Typography>
                  </Box>
                  <Collapse in={streamThoughtOpen}>
                    <Box
                      component="span"
                      data-testid="streaming-thought"
                      sx={{
                        display: "block",
                        mt: 0.5,
                        maxHeight: "5.5em",
                        overflowY: "auto",
                        fontSize: compact ? 10.5 : 12,
                        lineHeight: 1.35,
                        color: "text.secondary",
                        whiteSpace: "pre-wrap",
                        overflowWrap: "anywhere",
                      }}
                    >
                      {formatThoughtText(streamingDraft.thought)}
                      <Box
                        component="span"
                        sx={{
                          animation: "blink 1s step-end infinite",
                          ml: 0.5,
                        }}
                      >
                        |
                      </Box>
                    </Box>
                  </Collapse>
                  <Box
                    sx={{
                      fontSize: compact ? 10.5 : 12,
                      lineHeight: compact ? 1.35 : 1.4,
                      color: "text.secondary",
                      display: streamThoughtOpen ? "none" : "block",
                      pl: 3.5,
                    }}
                  >
                    {t("chat.thoughtStreaming")}
                  </Box>
                </Box>
              )}
              {streamingDraft.steps.length > 0 && (
                <Box sx={{ mb: compact ? 0.5 : 1 }}>
                  <InlineStepCard steps={streamingDraft.steps} compact={compact} />
                </Box>
              )}
              <Box
                sx={{
                  fontSize: compact ? 12 : 15,
                  lineHeight: compact ? 1.4 : 1.6,
                  whiteSpace: "pre-wrap",
                }}
              >
                {streamingDraft.narration || (
                  <ThinkingIndicator compact={compact} stalled={streamStalled} />
                )}
                {streamingDraft.narration && (
                  <Box
                    component="span"
                    sx={{ animation: "blink 1s step-end infinite" }}
                  >
                    |
                  </Box>
                )}
                {streamingDraft.narration && streamStalled && (
                  <Box
                    role="status"
                    sx={{ mt: 0.5, fontSize: compact ? 11 : 12, color: "text.secondary" }}
                  >
                    {t("chat.stillWorking")}
                  </Box>
                )}
              </Box>
            </Box>
            <style>{`
              @keyframes blink { 50% { opacity: 0; } }
              @keyframes pulse { 0%, 100% { opacity: 0.4; } 50% { opacity: 1; } }
            `}</style>
          </Box>
        )}
      </Box>

      {showScrollButton && <ScrollToBottomButton onClick={scrollToBottom} compact={compact} />}

      <ChatComposer
        key={composerKey}
        initialText={prefillText}
        onEdit={markEdited}
        onSend={sendFromComposer}
        onAbort={handleAbort}
        isStreaming={isStreaming || !!running || (!!recovery && !stopping)}
        disabled={disabled || stopping}
        maxChars={maxChars}
        placeholder={composerPlaceholder}
        compact={compact}
      />

      {notice}
    </Box>
  );
}
