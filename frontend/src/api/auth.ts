import { BRANDING_CHANGED_EVENT } from "../utils/brandingEvents";
import { flushSync } from "react-dom";
import { useState } from "react";
import { useConversationStore } from "@tessallite/shared-ui/stores/conversationStore";
import { useBuilderStore } from "../store/builderStore";
import { useModelEditorStore } from "../store/useModelEditorStore";
import { queryClient } from "./queryClient";

const SESSION_EXPIRY_KEY = "session_expires_at";
export const SESSION_AUTHENTICATED_EVENT = "tessallite:session-authenticated";

// Tab-local lifecycle state, not authentication authority. Each mounted consumer
// keeps its generation; teardown invalidates it even before unmount. Nothing is
// persisted or shared between tabs, and a reload starts with empty query caches.
let sessionGeneration = 0;

export function captureSession(): () => boolean {
  const generation = sessionGeneration;
  return () => generation === sessionGeneration;
}

export function useSessionGuard(): () => boolean {
  const [isCurrent] = useState(captureSession);
  return isCurrent;
}

export function setSessionExpiry(maxAgeSeconds: number): void {
  localStorage.setItem(
    SESSION_EXPIRY_KEY,
    String(Date.now() + maxAgeSeconds * 1000),
  );
}

export function getSessionExpiry(): number | null {
  try {
    const v = localStorage.getItem(SESSION_EXPIRY_KEY);
    return v ? Number(v) : null;
  } catch {
    return null;
  }
}

export function isSessionExpired(): boolean {
  const exp = getSessionExpiry();
  if (exp === null) return false;
  return exp < Date.now();
}

export function isSessionExpiringSoon(graceSeconds = 60): boolean {
  const exp = getSessionExpiry();
  if (exp === null) return false;
  const remaining = exp - Date.now();
  return remaining > 0 && remaining < graceSeconds * 1000;
}

export function clearSession(): void {
  // Fence pending mutation callbacks and effects before reset renders can run.
  sessionGeneration += 1;
  // Reset subscribers before clearing the cache, so their final render cannot
  // re-create queries using the previous session's cached observer data.
  flushSync(() => {
    useConversationStore.getState().resetSession();
    useBuilderStore.getState().reset();
    useModelEditorStore.getState().clearModel();
    localStorage.removeItem("tenant_id");
    localStorage.removeItem("user_role");
    localStorage.removeItem(SESSION_EXPIRY_KEY);
    window.dispatchEvent(new Event(BRANDING_CHANGED_EVENT));
  });
  // Also cancels in-flight queries and drops mutation results, before sign-in.
  queryClient.clear();
}

/** A UI lifecycle notice, emitted only after the existing server probe succeeds. */
export function dispatchSessionAuthenticated(): void {
  window.dispatchEvent(new Event(SESSION_AUTHENTICATED_EVENT));
}

export function dispatchSessionExpired(): void {
  window.dispatchEvent(new CustomEvent("tessallite:session-expired"));
}
