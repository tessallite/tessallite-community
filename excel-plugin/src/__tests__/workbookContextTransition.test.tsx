// Retain the real stream contract without loading unrelated chat components.
vi.mock('@tessallite/shared-ui', () => import('../../../shared-ui/src/types/streaming'));
import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getOwnWorkbookScope, useWorkbookContextTransition, type WorkbookScopeUpdate } from '../hooks/useWorkbookContextTransition';
import { createContextTransitionCoordinator } from '../utils/contextTransition';
import type { WorkbookScope } from '../utils/contextReadiness';
import { _resetWorkbookIdCache, getWorkbookId } from '../utils/workbookMetadata';
import { configureApiClient, getApiClientSession } from '../api/client';
import { useAuth } from '../hooks/useAuth';
import { getFunctionRuntimeContext, restoreFunctionContext, withSessionLock } from '../utils/storage';
import { markOfficeReady } from '../utils/officeReady';

const profileA = { id: 't:a@x', name: 'A', serverUrl: 'https://a.example', tenantId: 't', email: 'a@x', createdAt: '' };
const profileB = { id: 't:b@x', name: 'B', serverUrl: 'https://b.example', tenantId: 't', email: 'b@x', createdAt: '' };
const scopeA = {
  profile: profileA,
  modelContext: { projectId: 'project', modelId: 'model' },
  personaId: 'A', factGroupId: null, deployedVersionId: null,
};
const scopeB = {
  profile: profileB,
  modelContext: { projectId: 'project-b', modelId: 'model-b' },
  personaId: 'P2', factGroupId: 'group-b', deployedVersionId: 'version-b',
};

let persisted: Record<string, string>;
let failKey: string | null;
let failRead: boolean;
let failRecalc: boolean;
let recalcGate: Promise<void> | null;
let submitted: number;
let recordGate: Promise<void> | null;
let recordWriteStarted: (() => void) | null;

const recordOf = (workbookId: string) => JSON.parse(persisted[`tessallite_workbook_scope:${workbookId}`]);

/** Workbook B's pane signed in last: the stored session is its own. */
function workbookBOwnsTheStoredSession(): void {
  persisted = {
    tessallite_jwt: 'jwt-B',
    tessallite_session_profile: JSON.stringify(profileB),
    tessallite_scope_workbook: 'wb-B',
    'tessallite_workbook_scope:wb-A': JSON.stringify(scopeA),
    'tessallite_workbook_scope:wb-B': JSON.stringify(scopeB),
  };
}

function renderTransition(view: (scope: WorkbookScope | null) => boolean = () => true) {
  return renderHook(() => useWorkbookContextTransition(view, profileA));
}

function createRuntime() {
  return { storage: {
    getItem: async (key: string) => {
      if (failRead) throw new Error('read failed');
      return persisted[key] ?? null;
    },
    setItem: async (key: string, value: string) => {
      if (key === failKey) throw new Error('write failed');
      if (recordGate && key.startsWith('tessallite_workbook_scope:')) {
        recordWriteStarted?.();
        await recordGate;
      }
      persisted[key] = value;
    },
    removeItem: async (key: string) => { delete persisted[key]; },
  } };
}

let runtime: ReturnType<typeof createRuntime>;

beforeEach(() => {
  persisted = {
    tessallite_jwt: 'jwt-A',
    tessallite_session_profile: JSON.stringify(profileA),
    tessallite_scope_workbook: 'wb-A',
    'tessallite_workbook_scope:wb-A': JSON.stringify(scopeA),
  };
  failKey = null; failRead = false; failRecalc = false; submitted = 0;
  recalcGate = null;
  recordGate = null; recordWriteStarted = null;
  _resetWorkbookIdCache();
  runtime = createRuntime();
  vi.stubGlobal('OfficeRuntime', runtime);
  vi.stubGlobal('Excel', {
    run: async (callback: (context: unknown) => Promise<void>) => {
      // `submitted` counts recalculation requests that reached Excel.
      let calculated = false;
      return callback({
        workbook: { worksheets: { load: () => {}, items: [{ calculate: () => { calculated = true; } }] } },
        sync: async () => {
          if (recalcGate) await recalcGate;
          if (failRecalc) throw new Error('recalc failed');
          if (calculated) submitted++;
          calculated = false;
        },
      });
    },
  });
  vi.stubGlobal('Office', { context: { document: {
    url: 'C:\\reports\\a.xlsx',
    settings: {
      get: (key: string) => ({
        tessallite_workbook_id: 'wb-A', tessallite_workbook_address: 'C:\\reports\\a.xlsx',
      } as Record<string, string>)[key] ?? null,
      set: () => {},
      saveAsync: (done: (result: { status: string }) => void) => done({ status: 'succeeded' }),
    },
  } } });
  configureApiClient(profileA.serverUrl, undefined, 'jwt-A');
  restoreFunctionContext('jwt-A', scopeA);
});

afterEach(() => {
  vi.unstubAllGlobals();
  _resetWorkbookIdCache();
});

describe('worksheet scope reconciliation through the App transition hook', () => {
  it('formulas read the committed group and deployment when the workbook recalculates', async () => {
    let observed: unknown;
    recalcGate = { then: (done: () => void) => {
      void getFunctionRuntimeContext().then(context => { observed = context; done(); });
    } } as unknown as Promise<void>;
    const before = Number((await getFunctionRuntimeContext()).generation);
    const { result } = renderTransition();
    await act(async () => {
      await result.current.apply({ update: own => ({ ...own, factGroupId: 'group', deployedVersionId: 'version' }) });
    });
    expect(observed).toMatchObject({ factGroupId: 'group', deployedVersionId: 'version' });
    expect(Number((observed as { generation: string }).generation)).toBeGreaterThan(before);
    expect(result.current.readiness).toMatchObject({values:'submitted',
      committed:{factGroupId:'group',deployedVersionId:'version'}});
    expect(submitted).toBe(1);
  });

  it.each([
    ['success', null, false, 'B', 'submitted', 1],
    ['persistence failure', 'tessallite_workbook_scope:wb-A', false, 'A', 'stale', 0],
    ['Excel submission failure', null, true, 'B', 'stale', 0],
  ] as const)('%s retains the actual committed scope and truthful refresh state', async (_, key, recalc, own, values, count) => {
    failKey = key; failRecalc = recalc;
    let visible: string | null = 'A';
    const { result } = renderTransition(scope => {
      visible = scope?.personaId ?? null;
      return scope !== null;
    });
    await act(async () => {
      await result.current.apply({ update: scope => ({ ...scope, personaId: 'B' }) }).catch(() => {});
    });
    expect((await getFunctionRuntimeContext()).personaId).toBe(own);
    expect(recordOf('wb-A').personaId).toBe(own);
    expect(visible).toBe(own);
    expect(result.current.readiness.committed?.personaId).toBe(own);
    expect(result.current.readiness.values).toBe(values);
    expect(submitted).toBe(count);
  });

  it('reconciles B committed after C starts when C subsequently fails', async () => {
    const queue = createContextTransitionCoordinator();
    let release!: () => void;
    recordGate = new Promise<void>(resolve => { release = resolve; });
    const entered = new Promise<void>(resolve => { recordWriteStarted = resolve; });
    let visible: string | null = 'A';
    const { result } = renderTransition(scope => {
      visible = scope?.personaId ?? null;
      return scope !== null;
    });
    await act(async () => {
      const b = queue.begin();
      const writeB = queue.run(b, () => result.current.apply({
        isCurrent: b.isCurrent,
        update: own => ({ ...own, personaId: 'B' }),
      }));
      await entered;
      const c = queue.begin();
      const writeC = queue.run(c, () => result.current.apply({
        isCurrent: c.isCurrent,
        persist: async () => { throw new Error('C failed'); },
      })).catch(() => {});
      release();
      await Promise.all([writeB, writeC]);
    });
    expect(recordOf('wb-A').personaId).toBe('B');
    expect(visible).toBe('B');
    expect(result.current.readiness).toMatchObject({ pending: null, committed: { personaId: 'B' }, values: 'stale' });
    expect(submitted).toBe(0);
  });

  it('blocks unknown scope when reconciliation cannot read storage', async () => {
    failRead = true;
    const view = vi.fn(() => false);
    const { result } = renderTransition(view);
    await act(async () => {
      await result.current.apply({ update: own => ({ ...own, personaId: 'B' }) }).catch(() => {});
    });
    expect((await getFunctionRuntimeContext()).personaId).toBe('A');
    expect(result.current.readiness).toEqual({ pending: null, committed: null, values: 'blocked' });
    expect(view).toHaveBeenCalledWith(null);
    expect(submitted).toBe(0);
  });
});

describe('each open workbook keeps its own scope', () => {
  it('a committed transition records the scope as this workbook\'s own', async () => {
    const { result } = renderTransition();
    await act(async () => { await result.current.apply({ update: own => ({ ...own, personaId: 'B' }) }); });
    expect(persisted.tessallite_scope_workbook).toBe('wb-A');
    expect(recordOf('wb-A')).toMatchObject({
      profile: { id: profileA.id }, modelContext: { projectId: 'project', modelId: 'model' }, personaId: 'B',
    });
  });

  it.each<[string, WorkbookScopeUpdate | undefined, Record<string, unknown>]>([
    ['deployment only', own => ({ ...own, deployedVersionId: 'version-a2' }), { personaId: 'A', deployedVersionId: 'version-a2' }],
    ['persona only', own => ({ ...own, personaId: 'A2' }), { personaId: 'A2', deployedVersionId: null }],
    ['fact group only', own => ({ ...own, factGroupId: 'group-a', deployedVersionId: 'version-a' }),
      { personaId: 'A', factGroupId: 'group-a', deployedVersionId: 'version-a' }],
    ['retry', undefined, { personaId: 'A', factGroupId: null, deployedVersionId: null }],
  ])('a %s change after another workbook signed in keeps both scopes apart', async (_, update, expected) => {
    workbookBOwnsTheStoredSession();
    let visible: WorkbookScope | null = null;
    const { result } = renderTransition(scope => { visible = scope; return true; });
    await act(async () => { await result.current.apply({ update }); });

    expect(recordOf('wb-A')).toMatchObject({
      profile: { id: profileA.id }, modelContext: { projectId: 'project', modelId: 'model' }, ...expected,
    });
    expect(recordOf('wb-B')).toEqual(scopeB);
    expect(visible).toMatchObject({ profileId: profileA.id, projectId: 'project', modelId: 'model', ...expected });
    // This workbook's formulas use its own complete scope, nothing of B's.
    expect(await getFunctionRuntimeContext()).toMatchObject({
      jwt: 'jwt-A', profile: { id: profileA.id },
      modelContext: { projectId: 'project', modelId: 'model' }, ...expected,
    });
  });

  it('formulas keep this workbook\'s scope whatever another workbook stores (Bug-17480)', async () => {
    workbookBOwnsTheStoredSession();
    renderTransition();
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(await getFunctionRuntimeContext()).toMatchObject({
      jwt: 'jwt-A', profile: { id: profileA.id },
      modelContext: { projectId: 'project', modelId: 'model' }, personaId: 'A',
    });
    expect(persisted.tessallite_jwt).toBe('jwt-B');
    expect(submitted).toBe(0);
  });

  it('a scope saved for another account is not taken as this workbook\'s', async () => {
    persisted['tessallite_workbook_scope:wb-A'] = JSON.stringify({ ...scopeB, profile: { ...profileA, email: 'other@x' } });
    const { result } = renderTransition();
    await act(async () => { await result.current.apply({ update: own => ({ ...own, personaId: 'A2' }) }); });
    expect(recordOf('wb-A')).toMatchObject({ profile: { id: profileA.id }, modelContext: null, personaId: 'A2' });
  });
});

describe('each workbook file has its own identity', () => {
  let saveStatus: string;
  function openDocument(url: string, settings: Map<string, unknown>): void {
    vi.stubGlobal('Office', { context: { document: { url, settings: {
      get: (key: string) => settings.get(key) ?? null,
      set: (key: string, value: unknown) => { settings.set(key, value); },
      remove: (key: string) => { settings.delete(key); },
      saveAsync: (done: (result: { status: string }) => void) => done({ status: saveStatus }),
    } } } });
    _resetWorkbookIdCache();
  }

  beforeEach(() => { saveStatus = 'succeeded'; });

  it('a copy of a workbook gets its own id and starts from the scope the original saved', async () => {
    const original = new Map<string, unknown>([
      ['tessallite_workbook_id', 'wb-A'], ['tessallite_workbook_address', 'C:\\reports\\a.xlsx'],
    ]);
    const copy = new Map(original);
    openDocument('C:\\reports\\copy of a.xlsx', copy);
    const copyId = await getWorkbookId();
    expect(copyId).toBeTruthy();
    expect(copyId).not.toBe('wb-A');
    expect(copy.get('tessallite_workbook_id')).toBe(copyId);
    expect(recordOf(copyId!)).toEqual(scopeA);

    const { result } = renderTransition();
    await act(async () => { await result.current.apply({ update: own => ({ ...own, personaId: 'copy' }) }); });
    expect(recordOf(copyId!).personaId).toBe('copy');
    expect(recordOf('wb-A')).toEqual(scopeA);

    openDocument('C:\\reports\\a.xlsx', original);
    expect(await getWorkbookId()).toBe('wb-A');
  });

  it('a workbook saved under another name while open keeps its own scope beside the reopened original', async () => {
    const settings = new Map<string, unknown>([
      ['tessallite_workbook_id', 'wb-A'], ['tessallite_workbook_address', 'C:\\reports\\a.xlsx'],
    ]);
    openDocument('C:\\reports\\a.xlsx', settings);
    let stored = 'C:\\reports\\a.xlsx';
    let answers = true;
    // Excel leaves document.url at the first address; the file properties move.
    Object.assign(Office.context.document, {
      getFilePropertiesAsync: (done: (result: unknown) => void) => done(
        answers ? { status: 'succeeded', value: { url: stored } } : { status: 'failed' }),
    });
    expect(await getWorkbookId()).toBe('wb-A');
    stored = 'C:\\reports\\b.xlsx';
    // The original, open again, moves to another model before the copy is used.
    persisted['tessallite_workbook_scope:wb-A'] = JSON.stringify(scopeB);

    const { result } = renderTransition();
    await act(async () => { await result.current.apply({ update: own => ({ ...own, personaId: 'copy' }) }); });
    const copyId = settings.get('tessallite_workbook_id') as string;
    expect(copyId).not.toBe('wb-A');
    expect(recordOf(copyId)).toEqual({ ...scopeA, personaId: 'copy' });
    expect(recordOf('wb-A')).toEqual(scopeB);

    // An address Office cannot give is no sign of another document.
    answers = false;
    expect(await getWorkbookId()).toBe(copyId);
  });

  it('copies of a workbook made before ids carried an address get their own ids and keep their own scope', async () => {
    persisted.tessallite_entity_manifest = JSON.stringify({ version: 1, entries: [{
      id: 'kpi-1', type: 'kpi', displayName: 'Revenue', insertedAt: '', cellLocations: ['Sheet1!A1'], workbookId: 'wb-A',
    }] });
    const original = new Map<string, unknown>([['tessallite_workbook_id', 'wb-A']]);
    const copy = new Map(original);
    const { result } = renderTransition();

    openDocument('C:\\reports\\a.xlsx', original);
    const originalId = await getWorkbookId();
    await act(async () => { await result.current.apply({ update: own => ({ ...own, personaId: 'original' }) }); });
    openDocument('C:\\reports\\copy of a.xlsx', copy);
    const copyId = await getWorkbookId();
    await act(async () => { await result.current.apply({ update: own => ({ ...own, personaId: 'copy' }) }); });

    expect(originalId).toBeTruthy();
    expect(copyId).toBeTruthy();
    expect(new Set([originalId, copyId, 'wb-A']).size).toBe(3);
    // Each starts from the scope and usage records the earlier id held.
    expect(recordOf(originalId!)).toEqual({ ...scopeA, personaId: 'original' });
    expect(recordOf(copyId!)).toEqual({ ...scopeA, personaId: 'copy' });
    const manifest = JSON.parse(persisted.tessallite_entity_manifest);
    expect(manifest.entries.map((e: { workbookId: string }) => e.workbookId).sort())
      .toEqual([originalId, copyId, 'wb-A'].sort());

    // Reopened, each document reads its own id and its own persona.
    openDocument('C:\\reports\\a.xlsx', original);
    expect(await getWorkbookId()).toBe(originalId);
    expect((await getOwnWorkbookScope(profileA))?.personaId).toBe('original');
    openDocument('C:\\reports\\copy of a.xlsx', copy);
    expect(await getWorkbookId()).toBe(copyId);
    expect((await getOwnWorkbookScope(profileA))?.personaId).toBe('copy');
  });

  it('a workbook whose new id could not be saved has no saved scope and stores none', async () => {
    const settings = new Map<string, unknown>([['tessallite_workbook_id', 'wb-A']]);
    saveStatus = 'failed';
    openDocument('C:\\reports\\a.xlsx', settings);
    expect(await getWorkbookId()).toBeNull();
    expect([...settings]).toEqual([['tessallite_workbook_id', 'wb-A']]);
    // The shared context holds a scope for this connection; it is not this workbook's.
    expect(await getOwnWorkbookScope(profileA)).toBeNull();
    const before = { ...persisted };
    const { result } = renderTransition();
    await act(async () => {
      await expect(result.current.apply({ update: own => ({ ...own, personaId: 'lost' }) })).rejects.toThrow();
    });
    expect(persisted).toEqual(before);

    saveStatus = 'succeeded';
    const id = await getWorkbookId();
    expect(id).toBeTruthy();
    expect(id).not.toBe('wb-A');
    expect(settings.get('tessallite_workbook_address')).toBe('C:\\reports\\a.xlsx');
  });

  it('an id that could not be saved with the document is not used, and the next read tries again', async () => {
    const settings = new Map<string, unknown>();
    saveStatus = 'failed';
    openDocument('C:\\reports\\new.xlsx', settings);
    expect(await getWorkbookId()).toBeNull();
    expect(settings.has('tessallite_workbook_id')).toBe(false);

    saveStatus = 'succeeded';
    const id = await getWorkbookId();
    expect(id).toBeTruthy();
    expect(settings.get('tessallite_workbook_id')).toBe(id);
  });
});

describe('each workbook signs in to its own connection', () => {
  beforeEach(() => {
    markOfficeReady();
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
  });
  afterEach(() => { vi.useRealTimers(); });

  function usePane() {
    const auth = useAuth();
    return { ...auth, ...useWorkbookContextTransition(() => true, auth.activeProfile, auth.renewal) };
  }

  async function startPane() {
    const hook = renderHook(usePane);
    await waitFor(() => expect(hook.result.current.authState).not.toBe('loading'));
    return hook;
  }

  it('remembers only connection details and restores the selected profile after switching', async () => {
    persisted.tessallite_profiles = JSON.stringify([profileB]);
    const { result } = await startPane();
    await act(() => result.current.logout());
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: 'signed-in' }));
    await act(() => result.current.login({ ...profileA, password: 'entered' }, true));
    expect(JSON.parse(persisted.tessallite_profiles)[1]).toMatchObject({
      serverUrl: profileA.serverUrl, tenantId: profileA.tenantId, email: profileA.email,
    });
    expect(persisted.tessallite_profiles).not.toContain('entered');
    expect(persisted.tessallite_profiles).not.toContain('signed-in');
    await act(() => result.current.logout());
    expect(result.current.activeProfile).toEqual(JSON.parse(persisted.tessallite_profiles)[1]);
    await act(() => result.current.switchProfile(profileB.id));
    expect(result.current.activeProfile).toEqual(profileB);
  });

  it.each([false, true])('restores an unremembered server across URL spellings with the other profile removed=%s', async remove => {
    persisted.tessallite_profiles = JSON.stringify([profileA]);
    const { result } = await startPane();
    const login = async (serverUrl: string) => {
      vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: 'signed-in' }));
      await act(() => result.current.login({ ...profileA, serverUrl, password: 'entered' }, false));
    };
    await act(() => result.current.logout());
    await login(profileB.serverUrl + '/');
    const id = result.current.activeProfile?.id;
    await act(() => result.current.apply({ update: () => scopeB }));
    await act(() => result.current.logout());
    // The sign-in form offers this workbook's connection, not the remembered one.
    expect(result.current.activeProfile).toMatchObject({ serverUrl: profileB.serverUrl + '/', email: profileA.email });
    if (remove) await act(() => result.current.deleteProfile(profileA.id));
    await login(profileB.serverUrl);
    expect(result.current.activeProfile?.id).toBe(id);
    expect(await getOwnWorkbookScope(result.current.activeProfile)).toMatchObject({
      modelContext: scopeB.modelContext, personaId: scopeB.personaId,
    });
  });

  it('reconciles a saved legacy scope with the current profile after a fresh sign-in', async () => {
    const { result } = await startPane();
    await act(() => result.current.logout());
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: 'signed-in' }));
    await act(() => result.current.login({ ...profileA, password: 'entered' }, false));
    await act(() => result.current.apply());
    expect(result.current.readiness.committed).toMatchObject({
      profileId: result.current.activeProfile?.id, modelId: 'model', personaId: 'A',
    });
  });

  function grant(start: number, minutes: number, signedIn = start) {
    const iat = Math.floor(start / 1000);
    return 'header.' + btoa(JSON.stringify({ iat, exp: iat + minutes * 60, excel_deadline: Math.floor(signedIn / 1000) + 28800 })) + '.sig';
  }

  async function activePane(refused = false) {
    const start = Math.floor(Date.now() / 1000) * 1000;
    const original = persisted.tessallite_jwt = grant(start, 10);
    const next = grant(start + 5 * 60000, 10, start);
    vi.useFakeTimers({ now: start });
    const { result } = renderHook(usePane);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(() => result.current.apply());
    expect(result.current.readiness.values).toBe('submitted');
    vi.mocked(fetch).mockResolvedValueOnce(
      refused ? new Response(null, { status: 401 }) : Response.json({ access_token: next }),
    );
    window.dispatchEvent(new Event('keydown'));
    return { result, start, original, next };
  }

  it.each(['queued', 'rotation'])('publishes only the initiating sign-in during %s', async path => {
    const { result, next } = await activePane(path !== 'rotation');
    const storage = runtime.storage;
    const publications: Record<string, string>[] = [];
    Object.assign(storage, { setItems: async (items: Record<string, string>) => {
      if (items.tessallite_session_profile) publications.push(items);
      Object.assign(persisted, items);
    } });
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    let entered!: () => void;
    const started = new Promise<void>(resolve => { entered = resolve; });
    const read = storage.getItem;
    vi.spyOn(storage, 'getItem').mockImplementation(async key => {
      const value = await read(key);
      if (key === 'tessallite_workbook_scope:wb-A') {
        entered();
        if (path !== 'queued') await gate;
      }
      return value;
    });
    if (path === 'queued') void withSessionLock(() => gate);
    let publication: Promise<void> | undefined;
    await act(async () => {
      publication = result.current.apply({ update: own => ({ ...own, personaId: 'updated' }) });
      await started;
    });
    const replacement = grant(Date.now() + 300000, 60);
    try {
      await act(() => vi.advanceTimersByTimeAsync(300000));
      if (path !== 'rotation') {
        expect(result.current.authState).toBe('unauthenticated');
        vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: replacement }));
        await act(() => result.current.login({
          ...profileB, tenantId: 'other', serverUrl: profileA.serverUrl, password: 'entered',
        }, false));
        expect(result.current.authState).toBe('authenticated');
      }
    } finally {
      await act(async () => {
        release();
        await publication;
        await vi.advanceTimersByTimeAsync(0);
      });
    }
    if (path !== 'rotation') {
      expect(publications).toEqual([]);
      expect(submitted).toBe(1);
      await act(() => result.current.apply({ update: () => scopeB }));
    }
    const rotating = path === 'rotation';
    expect(publications).toHaveLength(1);
    expect(publications[0]).toMatchObject({
      tessallite_jwt: rotating ? next : replacement,
    });
    expect(await getFunctionRuntimeContext()).toMatchObject({
      jwt: rotating ? next : replacement,
      modelContext: rotating ? scopeA.modelContext : scopeB.modelContext,
      personaId: rotating ? 'updated' : 'P2',
      factGroupId: rotating ? null : 'group-b',
    });
    expect(JSON.parse(publications[0].tessallite_session_profile)).toMatchObject({
      email: rotating ? profileA.email : profileB.email,
      tenantId: rotating ? 't' : 'other', serverUrl: profileA.serverUrl,
    });
    expect(result.current.readiness.committed?.modelId).toBe(rotating ? 'model' : 'model-b');
    expect(submitted).toBe(rotating ? 3 : 2);
  });

  it.each(['completes', 'fails'])('returns to sign-in at once on refusal while a stalled shared write later %s', async outcome => {
    const { result, original } = await activePane(true);
    let release!: () => void;
    recordGate = new Promise(resolve => { release = resolve; });
    const started = new Promise<void>(resolve => { recordWriteStarted = resolve; });
    let publication!: Promise<void>;
    await act(async () => {
      publication = result.current.apply().catch(() => undefined);
      await started;
    });
    await act(() => vi.advanceTimersByTimeAsync(5 * 60000));
    expect(result.current.authState).toBe('unauthenticated');
    expect(getApiClientSession().jwt).toBeNull();

    if (outcome === 'fails') {
      failKey = 'tessallite_jwt';
    }
    const replacement = grant(Date.now(), 60);
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: replacement }));
    await act(() => result.current.login({ ...profileA, password: 'entered' }, false));
    await act(async () => {
      release();
      await publication;
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(result.current.authState).toBe('authenticated');
    expect(getApiClientSession().jwt).toBe(replacement);
    expect(persisted.tessallite_jwt).toBe(outcome === 'fails' ? original : '');
    failKey = null;
    recordGate = null;
    await act(() => result.current.apply());
    expect(persisted.tessallite_jwt).toBe(replacement);
  });

  it.each(['read', 'write'])('keeps both credentials unchanged after a failed shared %s until retry', async failure => {
    const { original, next } = await activePane();
    if (failure === 'read') failRead = true;
    else failKey = 'tessallite_jwt';
    await act(() => vi.advanceTimersByTimeAsync(5 * 60000));
    expect(getApiClientSession().jwt).toBe(original);
    expect(persisted.tessallite_jwt).toBe(original);
    expect(submitted).toBe(1);
    failKey = null;
    failRead = false;
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: next }));
    await act(() => vi.advanceTimersByTimeAsync(15000));
    expect(getApiClientSession().jwt).toBe(next);
    expect(persisted.tessallite_jwt).toBe(next);
    expect(submitted).toBe(2);
  });

  it('expires during a stalled shared write and discards its late publication', async () => {
    const { result } = await activePane();
    const storage = runtime.storage;
    const write = storage.setItem;
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    vi.spyOn(storage, 'setItem').mockImplementationOnce(async (key, value) => {
      await gate;
      await write(key, value);
    });
    try {
      await act(() => vi.advanceTimersByTimeAsync(10 * 60000));
      expect(result.current.authState).toBe('unauthenticated');
    } finally {
      await act(async () => { release(); });
    }
    expect(getApiClientSession().jwt).toBeNull();
    expect(persisted.tessallite_jwt).toBeFalsy();
  });

  it('renews again and enforces the original deadline while Excel is still busy', async () => {
    const { result, start, next } = await activePane();
    let release!: () => void;
    recalcGate = new Promise(resolve => { release = resolve; });
    try {
      await act(() => vi.advanceTimersByTimeAsync(5 * 60000));
      expect(persisted.tessallite_jwt).toBe(next);
      expect(result.current.readiness.values).toBe('pending');
      const final = grant(start + 10 * 60000, 470, start);
      vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: final }));
      window.dispatchEvent(new Event('keydown'));
      await act(() => vi.advanceTimersByTimeAsync(5 * 60000));
      expect(getApiClientSession().jwt).toBe(final);
      expect(persisted.tessallite_jwt).toBe(final);
      await act(() => vi.advanceTimersByTimeAsync(470 * 60000));
      expect(result.current.authState).toBe('unauthenticated');
      expect(persisted.tessallite_jwt).toBe('');
    } finally {
      await act(async () => { release(); });
    }
    expect(getApiClientSession().jwt).toBeNull();
    expect(submitted).toBe(2);
  });

  it('reports stale values after renewal and recovers on workbook retry', async () => {
    const { result, next } = await activePane();
    failRecalc = true;
    await act(() => vi.advanceTimersByTimeAsync(5 * 60000));
    expect(getApiClientSession().jwt).toBe(next);
    expect(persisted.tessallite_jwt).toBe(next);
    expect(result.current.readiness.values).toBe('stale');
    failRecalc = false;
    await act(() => result.current.apply());
    expect(result.current.readiness.values).toBe('submitted');
    expect(submitted).toBe(2);
  });

  it('waits for recent activity, renews once, and shares the replacement with formulas', async () => {
    const start = Date.now();
    const original = persisted.tessallite_jwt = grant(start, 60);
    const next = grant(start + 56 * 60000, 60, start);
    vi.useFakeTimers({ now: start });
    const { result } = renderHook(usePane);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(result.current.authState).toBe('authenticated');
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: next }));
    window.dispatchEvent(new Event('keydown'));
    await act(() => vi.advanceTimersByTimeAsync(56 * 60000));
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => {
      window.dispatchEvent(new Event('pointerdown'));
      window.dispatchEvent(new Event('keydown'));
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch).toHaveBeenCalledWith(profileA.serverUrl + '/api/v1/auth/refresh', expect.objectContaining({
      headers: expect.objectContaining({ Authorization: 'Bearer ' + original, 'X-Tessallite-Client': 'excel' }),
      credentials: 'omit',
    }));
    expect(getApiClientSession().jwt).toBe(next);
    expect(persisted.tessallite_jwt).toBe(next);
    expect(submitted).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(60 * 60000));
    expect(result.current.authState).toBe('unauthenticated');
    expect(persisted.tessallite_jwt).toBe('');
  });

  it('retries a temporary failure after activity in Excel and stops on refusal', async () => {
    const start = Date.now();
    persisted.tessallite_jwt = grant(start, 10);
    const selection = vi.fn();
    Object.assign(Office, { EventType: { DocumentSelectionChanged: 'selection' } });
    Object.assign(Office.context.document, { addHandlerAsync: selection });
    vi.useFakeTimers({ now: start });
    const { result } = renderHook(() => useAuth());
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    vi.mocked(fetch).mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(new Response(null, { status: 401 }));
    selection.mock.calls[0][1]();
    await act(() => vi.advanceTimersByTimeAsync(5 * 60000));
    expect(result.current.authState).toBe('authenticated');
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(result.current.authState).toBe('unauthenticated');
    expect(getApiClientSession().jwt).toBeNull();
    expect(persisted.tessallite_jwt).toBe('');
    expect(submitted).toBe(1);
  });

  it('does not restore a pending renewal after a switch or overwrite another workbook', async () => {
    const start = Date.now();
    persisted.tessallite_jwt = grant(start, 10);
    persisted.tessallite_profiles = JSON.stringify([profileB]);
    vi.useFakeTimers({ now: start });
    const { result } = renderHook(() => useAuth());
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(result.current.authState).toBe('authenticated');
    let finish!: (response: Response) => void;
    vi.mocked(fetch).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    window.dispatchEvent(new Event('keydown'));
    await act(() => vi.advanceTimersByTimeAsync(6 * 60000));
    workbookBOwnsTheStoredSession();
    persisted.tessallite_profiles = JSON.stringify([profileB]);
    await act(() => result.current.switchProfile(profileB.id));
    await act(async () => {
      finish(Response.json({ access_token: grant(start + 360000, 60, start) }));
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(getApiClientSession().jwt).toBeNull();
    expect(persisted.tessallite_jwt).toBe('jwt-B');
  });

  it('a workbook reopened while another workbook\'s session is stored asks to sign in to its own connection', async () => {
    workbookBOwnsTheStoredSession();
    configureApiClient('', undefined, null);
    const { result } = await startPane();
    expect(result.current.authState).toBe('unauthenticated');
    expect(result.current.activeProfile).toEqual(profileA);
    expect(getApiClientSession().jwt).toBeNull();
    expect((await getFunctionRuntimeContext()).jwt).toBeNull();
    expect(recordOf('wb-A')).toEqual(scopeA);
  });

  it('selects the remembered record for a resumed session with a legacy id', async () => {
    const saved = { ...profileA, id: 'other-id', name: 'My connection' };
    persisted.tessallite_profiles = JSON.stringify([saved]);
    const { result } = await startPane();
    expect(result.current.activeProfile).toEqual(saved);
    expect(result.current.authState).toBe('authenticated');
  });

  it('a workbook resumes the stored session of its own connection', async () => {
    configureApiClient('', undefined, null);
    const { result } = await startPane();
    expect(result.current.authState).toBe('authenticated');
    expect(getApiClientSession()).toEqual({ serverUrl: profileA.serverUrl, jwt: 'jwt-A' });
    // Its formulas are ready before the pane has loaded a project or a model.
    expect(await getFunctionRuntimeContext()).toMatchObject({ jwt: 'jwt-A', ...scopeA });
  });

  it('the same tenant and email on another server is another connection', async () => {
    const elsewhere = { ...profileA, serverUrl: 'https://other.example' };
    persisted['tessallite_workbook_scope:wb-A'] = JSON.stringify({ ...scopeA, profile: elsewhere });
    configureApiClient('', undefined, null);
    const { result } = await startPane();
    expect(result.current.authState).toBe('unauthenticated');
    expect(result.current.activeProfile).toEqual(elsewhere);
  });

  it.each(['sign-out', 'profile switch'])('%s in one workbook leaves another workbook\'s session and scope alone', async (action) => {
    workbookBOwnsTheStoredSession();
    persisted.tessallite_profiles = JSON.stringify([profileA, profileB]);
    const before = { ...persisted };
    const { result } = await startPane();
    configureApiClient(profileA.serverUrl, undefined, 'jwt-A');
    await act(async () => {
      if (action === 'sign-out') await result.current.logout();
      else await result.current.switchProfile(profileB.id);
    });
    // Only the local selection can change.
    const after = { ...persisted };
    delete after.tessallite_active_profile;
    delete after['tessallite_sign_out:wb-A'];
    expect(after).toEqual(before);
    expect(getApiClientSession().jwt).toBeNull();
  });

  it.each(['sign-out', 'switch', 'read', 'reopen', 'other workbook', 'selection record'])(
    'recovers incomplete credential cleanup on %s', async action => {
      persisted.tessallite_profiles = JSON.stringify([profileA, profileB]);
      const pane = await startPane();
      if (action === 'read') failRead = true;
      else failKey = action === 'selection record' ? 'tessallite_sign_out:wb-A' : 'tessallite_jwt';
      const { result } = pane;
      await act(() => action === 'sign-out' ? result.current.logout() : result.current.switchProfile(profileB.id));
      expect(result.current.authState).toBe('unauthenticated');
      expect(getApiClientSession().jwt).toBeNull();
      expect(result.current.teardown?.retry).toBeDefined();
      expect(result.current.activeProfile).toEqual(profileA);
      failRead = false;
      failKey = null;
      expect((await getFunctionRuntimeContext()).jwt).toBeNull();
      expect(persisted.tessallite_jwt).toBe(action === 'selection record' ? '' : 'jwt-A');
      if (action === 'other workbook') {
        persisted.tessallite_jwt = 'independent';
        persisted.tessallite_scope_workbook = 'wb-B';
      }
      if (action !== 'reopen') {
        await act(async () => { await result.current.teardown!.retry!(); });
        expect(result.current.teardown).toBeNull();
      }
      pane.unmount();
      const fresh = await startPane();
      await waitFor(() => expect(fresh.result.current.teardown).toBeNull());
      expect(fresh.result.current.authState).toBe('unauthenticated');
      expect(fresh.result.current.activeProfile).toEqual(action === 'sign-out' ? profileA : profileB);
      expect((await getFunctionRuntimeContext()).jwt).toBeNull();
      expect(persisted.tessallite_jwt).toBe(action === 'other workbook' ? 'independent' : '');
      expect(submitted).toBe(1);
    });

  it('removes the credential at sign-out while a scope change still waits for the workbook date system', async () => {
    const { result } = await startPane();
    let release!: () => void;
    const busy = new Promise<void>(resolve => { release = resolve; });
    vi.stubGlobal('Excel', { run: async (callback: (context: unknown) => Promise<unknown>) => callback({
      workbook: {
        functions: { date: () => ({ value: 36526, load: () => {} }) },
        worksheets: { load: () => {}, items: [] },
      },
      sync: () => busy,
    }) });
    let change!: Promise<void>;
    let ending!: Promise<void>;
    await act(async () => { change = result.current.apply({ update: () => scopeA }); });
    await act(async () => { ending = result.current.logout(); });
    expect(persisted.tessallite_jwt).toBe('');
    await act(async () => { release(); await Promise.allSettled([change, ending]); });
    expect(persisted.tessallite_jwt).toBe('');
    expect(result.current.authState).toBe('unauthenticated');
  });

  it('leaves a replacement session intact when an older sign-out releases Excel', async () => {
    const { result } = await startPane();
    let release!: () => void;
    recalcGate = new Promise(resolve => { release = resolve; });
    let ending!: Promise<void>;
    await act(async () => { ending = result.current.logout(); });
    expect(persisted.tessallite_jwt).toBe('');
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ access_token: 'replacement' }));
    await act(() => result.current.login({ ...profileB, password: 'entered' }, false));
    await act(async () => {
      release();
      await ending;
      await result.current.apply({ update: () => scopeB });
    });
    expect(submitted).toBe(1);
    expect(await getFunctionRuntimeContext()).toMatchObject({ jwt: 'replacement', modelContext: scopeB.modelContext });
    expect(result.current.activeProfile?.email).toBe(profileB.email);
  });

  it('sign-out ends the stored session when it is this pane\'s, and keeps the workbook\'s scope', async () => {
    const { result } = await startPane();
    await act(async () => { await result.current.logout(); });
    expect(persisted).toMatchObject({ tessallite_jwt: '', tessallite_scope_workbook: '' });
    expect((await getFunctionRuntimeContext()).jwt).toBeNull();
    expect(recordOf('wb-A')).toEqual(scopeA);
  });
});
