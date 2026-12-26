import { renewSession } from '../api/auth';
import { ApiError, configureApiClient, getApiClientSession, rotateSessionJwt, signInGeneration } from '../api/client';
import { readSharedJwt, removeJwt, replaceFunctionToken, setJwt, withSessionLock } from '../utils/storage';
import policy from './sessionRenewal.json';

// The pane uses signed times only for scheduling. The service checks the
// signature, lifetime and current authority on every renewal.
function schedule(jwt: string) {
  try {
    const { iat, exp, excel_deadline } = JSON.parse(atob(jwt.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
    if (![iat, exp, excel_deadline].every(Number.isSafeInteger) || exp <= iat || exp > excel_deadline) return null;
    const lead = Math.min(policy.leadSeconds, (exp - iat) / 2);
    return { deadline: excel_deadline, expires: exp * 1000, due: exp === excel_deadline ? Infinity : (exp - lead) * 1000 };
  } catch {
    return null;
  }
}

export type RenewalRefresh = { isCurrent: () => boolean };

export function startRenewal(onExpired: (jwt: string) => void, onPublished: (refresh: RenewalRefresh) => void) {
  const generation = signInGeneration();
  const session = getApiClientSession();
  if (!session.jwt) return;
  let token: string = session.jwt;
  const initial = schedule(token);
  if (!initial) return;
  let timing = initial;

  let stopped = false;
  let pending = false;
  let lastActivity = -Infinity;
  let timer: ReturnType<typeof setTimeout>;
  const current = () => !stopped && generation === signInGeneration() && getApiClientSession().jwt === token;

  function expire() {
    if (!current()) return;
    configureApiClient(session.serverUrl);
    onExpired(token);
  }

  async function check() {
    if (!current() || pending) return;
    clearTimeout(timer);
    const now = Date.now();
    if (now >= timing.expires) return expire();
    if (now < timing.due || now - lastActivity >= policy.activityMinutes * 60000) {
      const next = now < timing.due ? timing.due : timing.expires;
      timer = setTimeout(check, Math.min(next, timing.expires) - now);
      return;
    }

    pending = true;
    timer = setTimeout(expire, timing.expires - now);
    try {
      const renewed = (await renewSession()).access_token;
      const next = renewed && schedule(renewed);
      if (renewed && next && next.deadline === timing.deadline && next.expires > timing.expires && current()) {
        await withSessionLock(async () => {
          const publish = (await readSharedJwt()) === token;
          if (!current() || Date.now() >= timing.expires) return;
          // The stored sign-in follows only while it is still this one. Keep
          // the old credential and its expiry timer until it is replaced.
          if (publish) {
            await setJwt(renewed);
            if (!current() || Date.now() >= timing.expires) {
              if (await readSharedJwt() === renewed) await removeJwt();
              return;
            }
          }
          replaceFunctionToken(token, renewed);
          token = renewed;
          timing = next;
          rotateSessionJwt(renewed);
          clearTimeout(timer);
          timer = setTimeout(expire, timing.expires - Date.now());
          onPublished({ isCurrent: () => current() && token === renewed });
        });
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 403) expire();
      // A 401 already ended the session in the client. Other failures can
      // recover before expiry without retaining or resending the password.
    } finally {
      pending = false;
      if (current()) {
        timing.due = Math.max(timing.due, Date.now() + policy.retrySeconds * 1000);
        void check();
      }
    }
  }

  const activity = () => {
    lastActivity = Date.now();
    if (lastActivity >= timing.due) void check();
  };
  const events = ['pointerdown', 'keydown', 'wheel', 'input'];
  events.forEach(event => window.addEventListener(event, activity, true));
  const doc = typeof Office !== 'undefined' ? Office.context?.document : undefined;
  const selection = typeof Office !== 'undefined' ? Office.EventType?.DocumentSelectionChanged : undefined;
  if (selection) doc?.addHandlerAsync?.(selection, activity);
  void check();
  return () => {
    stopped = true;
    clearTimeout(timer);
    events.forEach(event => window.removeEventListener(event, activity, true));
    if (selection) doc?.removeHandlerAsync?.(selection, { handler: activity });
  };
}
