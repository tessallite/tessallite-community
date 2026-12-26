import { isStaleSession, type RequestSession } from "@tessallite/shared-ui/utils/browserIdentity";
import { CanceledError, type InternalAxiosRequestConfig } from "axios";
import { captureSession } from "./auth";
import { getCsrfToken } from "./csrf";

export { isStaleSession, type RequestSession };

// A request belongs to the browser sign-in selected when it was sent: the
// tab's session generation and the shared CSRF selector. Another tab can
// change the selector, so every client compares both when a response arrives.
const requestSession = new WeakMap<object, RequestSession>();

export function currentSession(): RequestSession {
  return { isCurrent: captureSession(), csrf: getCsrfToken() };
}

export function captureRequestSession(config: InternalAxiosRequestConfig): RequestSession {
  const session = currentSession();
  requestSession.set(config, session);
  return session;
}

export function requestSessionOf(config: InternalAxiosRequestConfig | undefined): RequestSession | undefined {
  return config && requestSession.get(config);
}

/** For a transport outside Axios: true while the sign-in selected at capture is still selected. */
export function captureBrowserIdentity(session = currentSession()): () => boolean {
  return () => !isStaleSession(session, getCsrfToken());
}

export function isLoginRequest(url: string): boolean {
  return url.includes("/auth/login") || url.includes("/auth/system/login");
}

export function validateResponseSession(config: InternalAxiosRequestConfig | undefined): void {
  const session = requestSessionOf(config);
  // Login can change its own selector before its response arrives.
  const csrf = isLoginRequest(config?.url ?? "") ? session?.csrf : getCsrfToken();
  if (isStaleSession(session, csrf)) throw new CanceledError("Session ended");
}

export function csrfInterceptor(config: InternalAxiosRequestConfig) {
  const csrf = getCsrfToken();
  if (csrf && !config.headers.has("X-CSRF-Token")) config.headers["X-CSRF-Token"] = csrf;
  config.headers["X-Requested-With"] = "TessalliteSPA";
  config.headers["X-Tessallite-Client"] = "spa";
  return config;
}
