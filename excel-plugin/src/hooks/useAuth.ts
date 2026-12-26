/**
 * Authentication hook.
 */
import { useState, useCallback, useEffect } from 'react';
import { startRenewal, type RenewalRefresh } from './sessionRenewal';
import { strings } from '../i18n/strings';
import { login as apiLogin, logout as apiLogout } from '../api/auth';
import { configureApiClient, getApiClientSession, signInGeneration } from '../api/client';
import {
  emptyScope, getStoredSession, restoreFunctionContext, getSignOut, saveSignOut, withSessionLock,
  getProfiles, saveProfile, removeProfile, setActiveProfile,
  getWorkbookScope, connectionId, sameConnection, clearSharedSessionIfOwn,
  ConnectionProfile,
} from '../utils/storage';
import { readWorkbookDateAnchor } from '../utils/excelDates';
import { getWorkbookId } from '../utils/workbookMetadata';
import { applyContextTransition } from '../functions';
import { startupRead } from '../utils/officeReady';

/**
 * The stored session this workbook may resume, and the connection it belongs
 * to. Storage holds the session of whichever pane published last; a workbook
 * that saved a scope for another connection signs in to its own connection
 * instead of adopting that session, and keeps its saved scope.
 */
async function readStartupSession() {
  const [{ jwt, profile: storedActive, workbookId: sessionWorkbookId }, storedProfiles, workbookId, dateAnchor] =
    await Promise.all([getStoredSession(), getProfiles(), getWorkbookId(), readWorkbookDateAnchor()]);
  const ending = workbookId ? await getSignOut(workbookId) : null;
  const scope = workbookId ? await getWorkbookScope(workbookId) : null;
  const saved = scope?.profile ?? null;
  const selected = storedProfiles.find(p => p.id === ending?.profileId);
  const matches = !saved || sameConnection(saved, storedActive);
  const active = selected ?? (matches ? storedActive : saved);
  const pending = ending?.pending && workbookId ? {
    jwt: sessionWorkbookId === workbookId ? jwt : null,
    profileId: ending.profileId,
  } : null;
  return { jwt: !ending && matches ? jwt : null, storedProfiles, active, pending, scope, dateAnchor };
}

export type AuthState = 'loading' | 'unauthenticated' | 'authenticated';

export interface LoginFormData {
  serverUrl: string;
  tenantId: string;
  email: string;
  password: string;
}

interface UseAuthReturn {
  authState: AuthState;
  teardown: { retry?: () => void } | null;
  renewal: RenewalRefresh | undefined;
  profiles: ConnectionProfile[];
  activeProfile: ConnectionProfile | null;
  login: (data: LoginFormData, remember: boolean, profileName?: string) => Promise<void>;
  logout: () => Promise<void>;
  switchProfile: (profileId: string) => Promise<void>;
  deleteProfile: (profileId: string) => Promise<void>;
}

export function useAuth(): UseAuthReturn {
  const [renewal, setRenewal] = useState<RenewalRefresh>();
  const [authState, setAuthState] = useState<AuthState>('loading');
  const [profiles, setProfiles] = useState<ConnectionProfile[]>([]);
  const [activeProfile, setActiveProfileState] = useState<ConnectionProfile | null>(null);

  const [teardown, setTeardown] = useState<UseAuthReturn['teardown']>(null);

  // This hook outlives the keyed catalogue tree. Clear the credential before
  // waiting for Office, even if an earlier calculation is still queued.
  const endSession = useCallback((jwt: string | null, profileId?: string, selected?: ConnectionProfile | null) => {
    const generation = signInGeneration();
    const isCurrent = () => generation === signInGeneration();
    setRenewal(undefined);
    setAuthState('unauthenticated');

    const finish = async () => {
      if (!isCurrent()) return;
      setTeardown({});
      try {
        const workbook = await getWorkbookId();
        await withSessionLock(async () => {
          try {
            if (workbook && isCurrent()) await saveSignOut(workbook, { pending: true, profileId });
          } finally {
            // A failed recovery-record write must not leave a usable bearer.
            if (jwt) await clearSharedSessionIfOwn(jwt);
          }
          if (profileId && isCurrent()) await setActiveProfile(profileId);
        });
        await applyContextTransition({ isCurrent });
        if (workbook && isCurrent()) {
          await withSessionLock(async () => {
            if (isCurrent()) await saveSignOut(workbook, { pending: false, profileId });
          });
        }
        if (!isCurrent()) return;
        if (selected !== undefined) setActiveProfileState(selected);
        setTeardown(null);
      } catch {
        if (isCurrent()) setTeardown({ retry: finish });
      }
    };
    return finish();
  }, []);

  useEffect(() => {
    (async () => {
      let stored: Awaited<ReturnType<typeof readStartupSession>>;
      try {
        stored = await startupRead(readStartupSession);
      } catch (err) {
        // Bug-13213: never leave the pane on its loading spinner; without the
        // stored session the user can still sign in.
        console.error('[Tessallite] could not read the stored session:', err);
        restoreFunctionContext(null, null);
        setAuthState('unauthenticated');
        return;
      }
      const { jwt, storedProfiles, active: storedActive, pending } = stored;
      // Formulas wait for this: they calculate under this workbook's own saved scope.
      restoreFunctionContext(jwt, stored.scope ?? emptyScope(storedActive), stored.dateAnchor);
      setProfiles(storedProfiles);
      setActiveProfileState(storedProfiles.find(p => sameConnection(p, storedActive)) ?? storedActive);
      if (pending) {
        configureApiClient(storedActive?.serverUrl ?? '');
        await endSession(pending.jwt, pending.profileId);
      } else if (jwt && storedActive) {
        configureApiClient(storedActive.serverUrl, endSession, jwt);
        setAuthState('authenticated');
      } else {
        setAuthState('unauthenticated');
      }
    })();
  }, [endSession]);

  useEffect(() => {
    if (authState !== 'authenticated') return;
    return startRenewal(endSession, setRenewal);
  }, [authState, activeProfile, endSession]);

  const login = useCallback(async (data: LoginFormData, remember: boolean, profileName?: string) => {
    const password = data.password;
    configureApiClient(data.serverUrl);

    const response = await apiLogin({
      tenant_id: data.tenantId,
      email: data.email,
      password,
    });

    // The pane keeps its token in memory. The functions context receives it
    // with this workbook's complete scope, when that scope is committed.
    const token = response.access_token;
    if (!token) throw new Error(strings.auth.loginFailed);

    const saved = profiles.find(p => sameConnection(p, data));
    const profile: ConnectionProfile = {
      id: saved?.id ?? connectionId(data),
      name: profileName || saved?.name || data.email,
      serverUrl: data.serverUrl,
      tenantId: data.tenantId,
      email: data.email,
      createdAt: new Date().toISOString(),
    };

    if (remember) {
      await saveProfile(profile);
      await setActiveProfile(profile.id);
      setProfiles(await getProfiles());
    }

    configureApiClient(data.serverUrl, endSession, token);
    setTeardown(null);
    setActiveProfileState(profile);
    setAuthState('authenticated');
  }, [profiles, endSession]);

  // Sign-out and profile switch end this pane's session only. The workbook's
  // saved scope stays for its next sign-in, and another workbook's pane,
  // signed in on its own, keeps its token and its scope.
  const logout = useCallback(async () => {
    const { serverUrl, jwt } = getApiClientSession();
    const ending = apiLogout();
    configureApiClient(serverUrl);
    await Promise.all([ending, endSession(jwt, undefined, activeProfile)]);
  }, [activeProfile, endSession]);

  const switchProfile = useCallback(async (profileId: string) => {
    const profile = profiles.find(p => p.id === profileId);
    if (!profile) return;
    const { jwt } = getApiClientSession();
    configureApiClient(profile.serverUrl);
    await endSession(jwt, profileId, profile);
  }, [profiles, endSession]);

  const deleteProfileFn = useCallback(async (profileId: string) => {
    await removeProfile(profileId);
    setProfiles(await getProfiles());
  }, []);

  return {
    authState,
    teardown,
    renewal,
    profiles,
    activeProfile,
    login,
    logout,
    switchProfile,
    deleteProfile: deleteProfileFn,
  };
}
