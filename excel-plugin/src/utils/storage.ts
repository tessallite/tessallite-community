/**
 * Storage abstraction — uses OfficeRuntime.storage exclusively.
 * localStorage is NOT used because JWTs stored there are accessible to
 * any JavaScript in the same origin (XSS vector).
 * Never stores passwords.
 */
import { CELL_MESSAGES } from './cellMessages';

declare const OfficeRuntime: {
  storage: {
    getItem(key: string): Promise<string | null>;
    setItem(key: string, value: string): Promise<void>;
    removeItem(key: string): Promise<void>;
  };
};

interface StorageBackend {
  getItem(key: string): Promise<string | null>;
  setItem(key: string, value: string): Promise<void>;
  setItems?(keyValues: Record<string, string>): Promise<void>;
  removeItem(key: string): Promise<void>;
}

class StorageUnavailableError extends Error {
  constructor() {
    super('Secure storage unavailable. OfficeRuntime.storage is required. Please upgrade to a supported version of Office.');
    this.name = 'StorageUnavailableError';
  }
}

function getBackend(): StorageBackend {
  if (typeof OfficeRuntime !== 'undefined' && OfficeRuntime?.storage) {
    return OfficeRuntime.storage;
  }
  return {
    getItem: () => Promise.reject(new StorageUnavailableError()),
    setItem: () => Promise.reject(new StorageUnavailableError()),
    removeItem: () => Promise.reject(new StorageUnavailableError()),
  };
}

function storage(): StorageBackend {
  return getBackend();
}

// Office storage is shared across panes. Serialize ownership checks with
// scope publication in WebView2 and queue writes locally on older hosts.
let writes = Promise.resolve();
export async function withSessionLock(work: () => Promise<void>): Promise<void> {
  if (typeof navigator !== 'undefined' && navigator.locks) {
    await navigator.locks.request(STORAGE_KEYS.JWT, work);
    return;
  }
  const next = writes.then(work);
  writes = next.catch(() => undefined);
  return next;
}

async function writeItems(keyValues: Record<string, string>): Promise<void> {
  const backend = storage();
  if (backend.setItems) {
    await backend.setItems(keyValues);
    return;
  }
  for (const [key, value] of Object.entries(keyValues)) {
    await backend.setItem(key, value);
  }
}

// Storage is one store per machine, shared by every open workbook. It keeps
// only what outlives a workbook: sign-in, preferences and saved scopes. The
// scope formulas calculate under is `functionContext`, below.
const STORAGE_KEYS = {
  JWT: 'tessallite_jwt',
  PROFILES: 'tessallite_profiles',
  ACTIVE_PROFILE_ID: 'tessallite_active_profile',
  SESSION_PROFILE: 'tessallite_session_profile',
  LAST_MODE: 'tessallite_last_mode',
  // Task 3: global insert-mode default (live formulas vs static snapshot).
  INSERT_MODE: 'tessallite_insert_mode',
  // The workbook whose sign-in the stored session came from.
  SESSION_WORKBOOK_ID: 'tessallite_scope_workbook',
  // Sign-out and scope records are independent, keyed by workbook id.
  SIGN_OUT_PREFIX: 'tessallite_sign_out:',
  WORKBOOK_SCOPE_PREFIX: 'tessallite_workbook_scope:',
} as const;

export interface ConnectionProfile {
  id: string;
  name: string;
  serverUrl: string;
  tenantId: string;
  email: string;
  createdAt: string;
}

export interface FunctionRuntimeContext {
  dateAnchor?: number;
  jwt: string | null;
  profile: ConnectionProfile | null;
  modelContext: {
    projectId: string;
    modelId: string;
    modelSlug?: string;
    modelName?: string;
  } | null;
  personaId: string | null;
  factGroupId?: string | null;
  deployedVersionId?: string | null;
  generation: string | null;
}

/** The scope of a workbook in which no model has been chosen. */
export function emptyScope(profile: ConnectionProfile | null): WorkbookScopeRecord {
  return { profile, modelContext: null, personaId: null, factGroupId: null, deployedVersionId: null };
}

const NO_CONTEXT: Omit<FunctionRuntimeContext, 'generation'> = { ...emptyScope(null), jwt: null };

// The scope this workbook's formulas calculate under. Excel runs one copy of
// the add-in page for each open workbook, holding both its pane and its
// formulas, so a module variable belongs to exactly one workbook.
let functionContext = NO_CONTEXT;
let generation = 0;
let markRestored: () => void = () => undefined;
const restored = new Promise<void>(resolve => { markRestored = resolve; });

/**
 * This workbook's formula context. A formula can start the add-in before the
 * pane has restored the workbook's session, so the read waits for that.
 */
export async function getFunctionRuntimeContext(): Promise<FunctionRuntimeContext> {
  await restored;
  return { ...functionContext, generation: String(generation) };
}

/** Set the context a workbook opens with. Without a session it is empty. */
export function restoreFunctionContext(
  jwt: string | null, scope: WorkbookScopeRecord | null, dateAnchor?: number,
): void {
  functionContext = jwt && scope ? { ...scope, jwt, dateAnchor } : NO_CONTEXT;
  markRestored();
}

/** Renewal replaces the token this workbook's formulas send, nothing else. */
export function replaceFunctionToken(previous: string, renewed: string): void {
  if (functionContext.jwt === previous) functionContext = { ...functionContext, jwt: renewed };
}

/** The last stored sign-in and the workbook it came from. */
export async function getStoredSession(): Promise<{
  jwt: string | null; profile: ConnectionProfile | null; workbookId: string | null;
}> {
  const [jwt, profile, workbookId] = await Promise.all([
    readSharedJwt(), getActiveProfile(), storage().getItem(STORAGE_KEYS.SESSION_WORKBOOK_ID),
  ]);
  return { jwt, profile, workbookId: workbookId || null };
}

/** One workbook's own scope: the formula context without the sign-in token, date system and generation. */
export type WorkbookScopeRecord = Omit<FunctionRuntimeContext, 'jwt' | 'generation' | 'dateAnchor'>;

export async function getWorkbookScope(workbookId: string): Promise<WorkbookScopeRecord | null> {
  const raw = await storage().getItem(STORAGE_KEYS.WORKBOOK_SCOPE_PREFIX + workbookId);
  return raw ? JSON.parse(raw) as WorkbookScopeRecord : null;
}

type Connection = Pick<ConnectionProfile, 'serverUrl' | 'tenantId' | 'email'>;

// Saved record ids can predate server-qualified profiles.
export function connectionId({ serverUrl, tenantId, email }: Connection): string {
  return JSON.stringify([serverUrl.replace(/\/$/, ''), tenantId, email]);
}

export function sameConnection(a: Connection | null | undefined, b: Connection | null | undefined): boolean {
  return !!(a?.serverUrl && a.tenantId && a.email && b && connectionId(a) === connectionId(b));
}

/**
 * Save `scope` as `workbookId`'s own scope, store its sign-in for the next
 * workbook that opens, and make both this workbook's formula context. The
 * formulas change only after the write succeeds, so they never run ahead of
 * the scope the pane shows. `dateAnchor` is the workbook's date system; the
 * caller reads it before taking the session lock, so a busy Excel never
 * delays a sign-out.
 */
export async function publishWorkbookScope(
  workbookId: string,
  scope: WorkbookScopeRecord,
  jwt: string,
  dateAnchor?: number,
): Promise<void> {
  await writeItems({
    [STORAGE_KEYS.WORKBOOK_SCOPE_PREFIX + workbookId]: JSON.stringify(scope),
    [STORAGE_KEYS.SIGN_OUT_PREFIX + workbookId]: '',
    [STORAGE_KEYS.JWT]: jwt,
    [STORAGE_KEYS.SESSION_WORKBOOK_ID]: workbookId,
    [STORAGE_KEYS.SESSION_PROFILE]: scope.profile ? JSON.stringify(scope.profile) : '',
  });
  restoreFunctionContext(jwt, scope, dateAnchor);
}

/**
 * A copied workbook starts under its own id, so later changes in either
 * workbook leave the other's record alone. A copy that is opened starts from
 * the scope its source saved. A workbook saved under another name while it is
 * open keeps the scope it is working in: the source can be open again by then,
 * and its record can already hold a later choice.
 */
export async function copyWorkbookScope(fromWorkbookId: string, toWorkbookId: string): Promise<void> {
  const { jwt, dateAnchor: _dateAnchor, ...open } = functionContext;
  const raw = jwt
    ? JSON.stringify(open)
    : await storage().getItem(STORAGE_KEYS.WORKBOOK_SCOPE_PREFIX + fromWorkbookId);
  if (raw) await storage().setItem(STORAGE_KEYS.WORKBOOK_SCOPE_PREFIX + toWorkbookId, raw);
}

// Keep only the requested connection id across pane closure. A new scope
// publication retires the marker under the same session lock.
interface SignOutRecord {
  pending: boolean;
  profileId?: string;
}

export async function getSignOut(workbook: string): Promise<SignOutRecord | null> {
  const raw = await storage().getItem(STORAGE_KEYS.SIGN_OUT_PREFIX + workbook);
  return raw ? JSON.parse(raw) : null;
}

export async function saveSignOut(workbook: string, record: SignOutRecord): Promise<void> {
  await storage().setItem(STORAGE_KEYS.SIGN_OUT_PREFIX + workbook,
    record.pending || record.profileId ? JSON.stringify(record) : '');
}

// Caller holds the session lock across selection and cleanup.
export async function clearSharedSessionIfOwn(jwt: string): Promise<void> {
  if (!jwt) return;
  if (functionContext.jwt === jwt) functionContext = NO_CONTEXT;
  if ((await readSharedJwt()) !== jwt) return;
  await writeItems({
    [STORAGE_KEYS.JWT]: '',
    [STORAGE_KEYS.SESSION_PROFILE]: '',
    [STORAGE_KEYS.SESSION_WORKBOOK_ID]: '',
  });
  if (await readSharedJwt() === jwt) throw new Error(CELL_MESSAGES.sessionRemovalFailed);
}

export async function readSharedJwt(): Promise<string | null> {
  return (await storage().getItem(STORAGE_KEYS.JWT)) || null;
}

export async function getJwt(): Promise<string | null> {
  try {
    return await readSharedJwt();
  } catch {
    return null;
  }
}

export async function setJwt(jwt: string): Promise<void> {
  await storage().setItem(STORAGE_KEYS.JWT, jwt);
}

export async function removeJwt(): Promise<void> {
  await storage().removeItem(STORAGE_KEYS.JWT);
}

export async function getProfiles(): Promise<ConnectionProfile[]> {
  try {
    const stored = await storage().getItem(STORAGE_KEYS.PROFILES);
    return stored ? JSON.parse(stored) : [];
  } catch {
    return [];
  }
}

export async function saveProfile(profile: ConnectionProfile): Promise<void> {
  const profiles = await getProfiles();
  const existing = profiles.findIndex(p => p.id === profile.id);
  if (existing >= 0) {
    profiles[existing] = profile;
  } else {
    profiles.push(profile);
  }
  await storage().setItem(STORAGE_KEYS.PROFILES, JSON.stringify(profiles));
}

export async function removeProfile(profileId: string): Promise<void> {
  const profiles = await getProfiles();
  const filtered = profiles.filter(p => p.id !== profileId);
  await storage().setItem(STORAGE_KEYS.PROFILES, JSON.stringify(filtered));
}

export async function getActiveProfile(): Promise<ConnectionProfile | null> {
  try {
    const session = await storage().getItem(STORAGE_KEYS.SESSION_PROFILE);
    if (session) return JSON.parse(session) as ConnectionProfile;

    const id = await storage().getItem(STORAGE_KEYS.ACTIVE_PROFILE_ID);
    if (!id) return null;
    const profiles = await getProfiles();
    return profiles.find(p => p.id === id) || null;
  } catch {
    return null;
  }
}

export async function setActiveProfile(profileId: string): Promise<void> {
  await storage().setItem(STORAGE_KEYS.ACTIVE_PROFILE_ID, profileId);
}

export async function setSessionProfile(profile: ConnectionProfile): Promise<void> {
  await storage().setItem(STORAGE_KEYS.SESSION_PROFILE, JSON.stringify(profile));
}

export async function getLastMode(): Promise<string | null> {
  try {
    return await storage().getItem(STORAGE_KEYS.LAST_MODE);
  } catch {
    return null;
  }
}

export async function setLastMode(mode: string): Promise<void> {
  await storage().setItem(STORAGE_KEYS.LAST_MODE, mode);
}

/** The model this workbook works with. */
export async function getModelContext(): Promise<FunctionRuntimeContext['modelContext']> {
  return functionContext.modelContext;
}

/** Bug-6912: every in-flight formula and cached value of the old generation is stale. */
export function bumpCacheGeneration(minGeneration = 0): void {
  generation = Math.max(generation + 1, minGeneration);
}

// ---------------------------------------------------------------------------
// Task 3: Global insert-mode default
// ---------------------------------------------------------------------------

export type InsertMode = 'live' | 'static';

/**
 * Read the persisted insert-mode preference. Defaults to 'live' when unset.
 */
export async function getInsertMode(): Promise<InsertMode> {
  try {
    const stored = await storage().getItem(STORAGE_KEYS.INSERT_MODE);
    if (stored === 'static') return 'static';
    return 'live';
  } catch {
    return 'live';
  }
}

/**
 * Persist the insert-mode preference.
 */
export async function setInsertMode(mode: InsertMode): Promise<void> {
  await storage().setItem(STORAGE_KEYS.INSERT_MODE, mode);
}

// When a formula of this workbook last ran, for the pane's binding check.
let functionsRanAt: number | null = null;

export function setCfHeartbeat(): void {
  functionsRanAt = Date.now();
}

export function getCfHeartbeat(): number | null {
  return functionsRanAt;
}

/** A binding acknowledgement must come from the current task-pane session. */
export function isCfHeartbeatCurrent(
  heartbeat: number | null,
  probeStartedAt: number,
): boolean {
  return heartbeat !== null && Number.isFinite(heartbeat) && heartbeat >= probeStartedAt;
}
