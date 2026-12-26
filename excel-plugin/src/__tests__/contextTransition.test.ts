// Retain the real stream contract without loading unrelated chat components.
vi.mock('@tessallite/shared-ui', () => import('../../../shared-ui/src/types/streaming'));
/**
 * F-025-03: persona/profile/model transitions must not leave or re-cache stale
 * governed values. `applyContextTransition` is the single awaited operation the
 * pane runs AFTER persisting the new governed scope. It must:
 *   - clear the local caches,
 *   - await a cross-runtime generation bump (so the separate functions runtime
 *     can only ever observe the new generation alongside the already-persisted
 *     new scope), and
 *   - recalculate every cell of the pane's own workbook so already-inserted
 *     cells recompute under the new scope without the user invoking anything.
 *
 * The original defect bumped the generation before the scope was persisted and
 * never requested a rebuild on a persona switch, so cells kept the previous
 * persona's values. These tests pin the two guarantees at the boundary.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { createContextTransitionCoordinator } from '../utils/contextTransition';

const mockStorage: Record<string, string> = {};

function stubOfficeRuntime() {
  (globalThis as Record<string, unknown>).OfficeRuntime = {
    storage: {
      getItem: async (key: string) => mockStorage[key] ?? null,
      setItem: async (key: string, value: string) => { mockStorage[key] = value; },
      removeItem: async (key: string) => { delete mockStorage[key]; },
    },
  };
}

interface RecalcCapture {
  calls: string[];
}

function stubExcel(capture: RecalcCapture) {
  (globalThis as Record<string, unknown>).Excel = {
    CalculationType: { fullRebuild: 'FullRebuild' },
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    run: (fn: (ctx: any) => Promise<void>) => {
      const sheet = (name: string) => ({
        calculate: (markAllDirty: boolean) => { capture.calls.push(`${name}:${markAllDirty}`); },
      });
      const context = {
        workbook: {
          application: {
            calculate: (type: string) => { capture.calls.push(`application:${type}`); },
          },
          worksheets: { load: () => {}, items: [sheet('Sheet1'), sheet('Sheet2')] },
        },
        sync: async () => {},
      };
      return fn(context);
    },
  };
}

beforeEach(() => {
  Object.keys(mockStorage).forEach((k) => delete mockStorage[k]);
  stubOfficeRuntime();
  (globalThis as Record<string, unknown>).CustomFunctions = { associate: () => {} };
});

afterEach(() => {
  delete (globalThis as Record<string, unknown>).Excel;
  vi.resetModules();
});

describe('applyContextTransition (F-025-03)', () => {
  it('rejects when Excel refuses recalculation after the new scope commits', async () => {
    stubExcel({ calls: [] });
    (globalThis as any).Excel.run = async () => { throw new Error('recalculation rejected'); };
    const { applyContextTransition } = await import('../functions');
    await expect(applyContextTransition({
      persist: async () => { mockStorage.tessallite_active_persona = 'B'; },
    })).rejects.toThrow('recalculation rejected');
    expect(mockStorage.tessallite_active_persona).toBe('B');
  });

  it('starts a new generation, so a formula already running cannot return an old value', async () => {
    stubExcel({ calls: [] });
    const { applyContextTransition } = await import('../functions');
    const before = await readGeneration();
    await applyContextTransition();
    expect(await readGeneration()).toBeGreaterThan(before);
  });

  it('recalculates every cell of this workbook, and no other open workbook', async () => {
    const capture: RecalcCapture = { calls: [] };
    stubExcel(capture);
    const { applyContextTransition } = await import('../functions');

    await applyContextTransition();
    // The recalculation is requested by the transition itself — not left to
    // the user pressing Ctrl+Alt+F9. An application-wide calculation would
    // recompute another open workbook under this workbook's scope.
    expect(capture.calls).toEqual(['Sheet1:true', 'Sheet2:true']);
  });

  it('rejects when the Excel host is unavailable instead of claiming refreshed values', async () => {
    // No Excel global — pane-only / test host.
    const { applyContextTransition } = await import('../functions');
    await expect(applyContextTransition()).rejects.toThrow('Worksheet values have not been refreshed');
  });
});

describe('context transition generation (Bug-9826)', () => {
  it('lets only the newest overlapping health poll publish its result (R7-06)', async () => {
    const coordinator = createContextTransitionCoordinator();
    const accepted: string[] = [];
    let releaseOlder!: () => void;
    let releaseNewer!: () => void;
    const olderGate = new Promise<void>(resolve => { releaseOlder = resolve; });
    const newerGate = new Promise<void>(resolve => { releaseNewer = resolve; });

    const older = coordinator.begin();
    const olderResult = olderGate.then(() => {
      if (older.isCurrent()) accepted.push('older failure');
    });
    const newer = coordinator.begin();
    const newerResult = newerGate.then(() => {
      if (newer.isCurrent()) accepted.push('newer success');
    });

    releaseNewer();
    await newerResult;
    releaseOlder();
    await olderResult;

    expect(accepted).toEqual(['newer success']);
  });

  it('aborts the older generation and commits only the latest queued transition', async () => {
    const coordinator = createContextTransitionCoordinator();
    const events: string[] = [];
    let releaseFirst!: () => void;
    const firstGate = new Promise<void>((resolve) => {
      releaseFirst = resolve;
    });
    let firstStarted!: () => void;
    const firstStartedPromise = new Promise<void>((resolve) => {
      firstStarted = resolve;
    });

    const first = coordinator.begin();
    const firstRun = coordinator.run(first, async (current) => {
      events.push('first-state');
      firstStarted();
      await firstGate;
      if (current.isCurrent()) events.push('first-storage');
    });
    await firstStartedPromise;

    const second = coordinator.begin();
    const secondRun = coordinator.run(second, async (current) => {
      if (current.isCurrent()) events.push('second-storage');
    });
    releaseFirst();
    await Promise.all([firstRun, secondRun]);

    expect(first.generation).toBe(1);
    expect(second.generation).toBe(2);
    expect(first.signal.aborted).toBe(true);
    expect(events).toEqual(['first-state', 'second-storage']);
  });

  it('uses a strictly increasing cache generation for rapid transitions', async () => {
    const { bumpCacheGeneration } = await import('../utils/storage');

    bumpCacheGeneration(1);
    const first = await readGeneration();
    bumpCacheGeneration(1);
    const second = await readGeneration();

    expect(first).toBeGreaterThan(0);
    expect(second).toBeGreaterThan(first);
  });

  it('skips obsolete storage, cache invalidation, and recalculation work', async () => {
    const capture: RecalcCapture = { calls: [] };
    stubExcel(capture);
    const { applyContextTransition } = await import('../functions');
    const events: string[] = [];
    let releaseFirst!: () => void;
    const firstGate = new Promise<void>((resolve) => {
      releaseFirst = resolve;
    });
    let firstPersistStarted!: () => void;
    const firstPersistStartedPromise = new Promise<void>((resolve) => {
      firstPersistStarted = resolve;
    });
    let firstCurrent = true;

    const first = applyContextTransition({
      generation: 1,
      isCurrent: () => firstCurrent,
      persist: async () => {
        events.push('first-storage');
        firstPersistStarted();
        await firstGate;
        if (firstCurrent) events.push('first-storage-commit');
      },
    });
    await firstPersistStartedPromise;
    firstCurrent = false;

    const second = applyContextTransition({
      generation: 2,
      isCurrent: () => true,
      persist: async () => {
        events.push('second-storage-commit');
      },
    });
    releaseFirst();
    await Promise.all([first, second]);

    expect(events).toEqual(['first-storage', 'second-storage-commit']);
    expect(capture.calls).toEqual(['Sheet1:true', 'Sheet2:true']);
    expect(await readGeneration()).toBeGreaterThanOrEqual(2);
  });
});

async function readGeneration(): Promise<number> {
  const { getFunctionRuntimeContext, restoreFunctionContext } = await import('../utils/storage');
  restoreFunctionContext(null, null);
  return Number((await getFunctionRuntimeContext()).generation);
}

describe('refreshCustomFunctionValues (F-025-03: awaitable)', () => {
  it('bumps generation and recalculates this workbook, and is awaitable', async () => {
    const capture: RecalcCapture = { calls: [] };
    stubExcel(capture);
    const { refreshCustomFunctionValues } = await import('../functions');
    const before = await readGeneration();

    const result = refreshCustomFunctionValues();
    expect(result).toBeInstanceOf(Promise);
    await result;

    expect(await readGeneration()).toBeGreaterThan(before);
    expect(capture.calls).toEqual(['Sheet1:true', 'Sheet2:true']);
  });
});
