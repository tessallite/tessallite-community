import { describe, it, expect, vi, beforeEach } from 'vitest';
import { CELL_MESSAGES } from '../utils/cellMessages';
import {
  FunctionBatcher,
  MeasureRefusal,
  computeShapeKey,
  computeResultKey,
  type BatchExecutor,
  type FormulaFilter,
} from '../utils/functionBatcher';

const completeResult = (values: Map<string, number | string | null>) => ({
  values,
  complete: true,
});

describe('computeShapeKey', () => {
  it('groups invocations with the same model and filter columns', () => {
    const key1 = computeShapeKey('inventory', [['region', 'EU']]);
    const key2 = computeShapeKey('inventory', [['region', 'US']]);
    expect(key1).toBe(key2);
  });

  it('separates invocations with different filter columns', () => {
    const key1 = computeShapeKey('inventory', [['region', 'EU']]);
    const key2 = computeShapeKey('inventory', [['country', 'DE']]);
    expect(key1).not.toBe(key2);
  });

  it('separates invocations with different models', () => {
    const key1 = computeShapeKey('inventory', []);
    const key2 = computeShapeKey('sales', []);
    expect(key1).not.toBe(key2);
  });

  it('sorts filter columns for deterministic keys', () => {
    const key1 = computeShapeKey('m', [['b', 'x'], ['a', 'y']]);
    const key2 = computeShapeKey('m', [['a', 'y'], ['b', 'x']]);
    expect(key1).toBe(key2);
  });


});

describe('computeResultKey', () => {
  it('is unique per filter value', () => {
    const key1 = computeResultKey('cost', [['region', 'EU']]);
    const key2 = computeResultKey('cost', [['region', 'US']]);
    expect(key1).not.toBe(key2);
  });

  it('separates keys by measure for the same filters', () => {
    const k1 = computeResultKey('cost', [['region', 'EU']]);
    const k2 = computeResultKey('revenue', [['region', 'EU']]);
    expect(k1).not.toBe(k2);
  });

  it('R2: distinct multi-column tuples with delimiter-bearing values get DISTINCT keys', () => {
    const a = computeResultKey('cost', [['a', 'p'], ['b', 'q|b=r']]);
    const b = computeResultKey('cost', [['a', 'p|b=q'], ['b', 'r']]);
    expect(a).not.toBe(b);
  });

  it('sorts multiple filter pairs', () => {
    const key1 = computeResultKey('cost', [['b', '2'], ['a', '1']]);
    const key2 = computeResultKey('cost', [['a', '1'], ['b', '2']]);
    expect(key1).toBe(key2);
  });

  it('keeps SQL NULL distinct from literal text and empty text', () => {
    const nullKey = computeResultKey('cost', [['region', null]]);
    expect(nullKey).not.toBe(computeResultKey('cost', [['region', 'null']]));
    expect(nullKey).not.toBe(computeResultKey('cost', [['region', '']]));
  });

});

describe('FunctionBatcher', () => {
  let executor: ReturnType<typeof vi.fn<BatchExecutor>>;
  let batcher: FunctionBatcher;

  beforeEach(() => {
    vi.useFakeTimers();
    // Default executor: for no-filter invocations, return 42 for every measure.
    executor = vi.fn<BatchExecutor>().mockImplementation(
      async (_model, measures, singleValueFilters, _dimensionColumns, _filterValueSets) => {
        const results = new Map<string, number | string | null>();
        for (const measure of measures) {
          const key = computeResultKey(measure, singleValueFilters);
          results.set(key, 42);
        }
        return completeResult(results);
      },
    );
    batcher = new FunctionBatcher(async () => ({ key: 'shared', execute: executor }), 50);
  });

  it.each([
    { cells: 300, columns: 2, requests: [300] },
    { cells: 1100, columns: 1, requests: [1000, 100] },
  ])('Bug-19491: fills $cells cells from requests of $requests members', async ({ cells, columns, requests }) => {
    const filtersOf = (i: number): FormulaFilter[] =>
      [['code', `c${i}`], ['id', `i${i}`]].slice(0, columns) as FormulaFilter[];
    executor.mockImplementation(async () => completeResult(new Map(
      Array.from({ length: cells }, (_, i) => [computeResultKey('cost', filtersOf(i)), i]))));

    const values = Promise.all(Array.from({ length: cells }, (_, i) => batcher.enqueue('inv', 'cost', filtersOf(i))));
    await vi.runAllTimersAsync();

    expect(await values).toEqual(Array.from({ length: cells }, (_, i) => i));
    expect(executor.mock.calls.map(([, , , , members]) => members.get('code')?.size)).toEqual(requests);
  });

  it('coalesces invocations within the window', async () => {
    const p1 = batcher.enqueue('inv', 'cost', []);
    const p2 = batcher.enqueue('inv', 'revenue', []);
    await vi.advanceTimersByTimeAsync(0);
    expect(batcher.pendingCount).toBe(2);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1).toBe(42);
    expect(r2).toBe(42);
    // Should have been called once (both measures in the same group).
    expect(executor).toHaveBeenCalledTimes(1);
  });

  it('separates groups by shape key', async () => {
    const p1 = batcher.enqueue('inv', 'cost', []);
    const p2 = batcher.enqueue('inv', 'cost', [['region', 'EU']]);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    await Promise.all([p1, p2]);
    // Two different shape keys = two separate executor calls.
    expect(executor).toHaveBeenCalledTimes(2);
  });

  it('fans results out to individual promises', async () => {
    executor.mockImplementation(async (_model, measures, singleValueFilters) => {
      const results = new Map<string, number | string | null>();
      for (const measure of measures) {
        const key = computeResultKey(measure, singleValueFilters);
        results.set(key, measure === 'cost' ? 100 : 200);
      }
      return completeResult(results);
    });

    const p1 = batcher.enqueue('inv', 'cost', []);
    const p2 = batcher.enqueue('inv', 'revenue', []);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    expect(await p1).toBe(100);
    expect(await p2).toBe(200);
  });

  it('returns null for measures not in the result', async () => {
    executor.mockImplementation(async () => completeResult(new Map()));

    const p = batcher.enqueue('inv', 'missing', []);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    expect(await p).toBeNull();
  });

  it('rejects all promises on executor error', async () => {
    executor.mockRejectedValue(new Error('Network failure'));

    const p1 = batcher.enqueue('inv', 'cost', []);
    const p2 = batcher.enqueue('inv', 'revenue', []);

    const r1 = p1.catch((e: Error) => e);
    const r2 = p2.catch((e: Error) => e);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    const e1 = await r1;
    const e2 = await r2;
    expect(e1).toBeInstanceOf(Error);
    expect((e1 as Error).message).toBe('Network failure');
    expect(e2).toBeInstanceOf(Error);
    expect((e2 as Error).message).toBe('Network failure');
    expect(executor).toHaveBeenCalledTimes(1);
  });

  it.each(['accessDenied', 'dateRequired', 'unknownField', 'combination', 'invalid'] as const)(
    'isolates %s while coalescing duplicate cells', async reason => {
      executor.mockImplementation(async (_model, measures, singleValueFilters) => {
        if (measures.length > 1 || measures[0] === 'restricted_total') {
          throw new MeasureRefusal(CELL_MESSAGES[reason]);
        }
        return completeResult(new Map([
          [computeResultKey('allowed_average', singleValueFilters), 1807.2056617],
        ]));
      });

      const deniedFirst = batcher.enqueue('modely', 'restricted_total', [])
        .catch((error: Error) => error);
      const allowed = batcher.enqueue('modely', 'allowed_average', []);
      const deniedDuplicate = batcher.enqueue('modely', 'restricted_total', [])
        .catch((error: Error) => error);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      expect(await allowed).toBe(1807.2056617);
      for (const result of await Promise.all([deniedFirst, deniedDuplicate])) {
        expect(result).toBeInstanceOf(Error);
        expect((result as Error).message).toBe(CELL_MESSAGES[reason]);
      }

      // One mixed request plus one governed request per distinct measure. The
      // duplicate restricted cells share one request rather than fanning out.
      expect(executor).toHaveBeenCalledTimes(3);
      expect(executor.mock.calls[0][1]).toEqual(['restricted_total', 'allowed_average']);
      expect(executor.mock.calls.slice(1).map(call => call[1])).toEqual(
        expect.arrayContaining([['restricted_total'], ['allowed_average']]),
      );
    });

  it('rejects a calculation invalidated during scope acquisition before it can dispatch', async () => {
    batcher = new FunctionBatcher(async () => ({ key: 'original', execute: executor }));
    const cell = batcher.enqueue('inv', 'cost', []);
    batcher.invalidate();
    await expect(cell).rejects.toThrow(CELL_MESSAGES.batcherInvalidated);
    await vi.runAllTimersAsync();
    expect(executor).not.toHaveBeenCalled();
  });

  it('invalidate() rejects pending invocations', async () => {
    const p = batcher.enqueue('inv', 'cost', []);
    const caught = p.catch((e: Error) => e);
    await vi.advanceTimersByTimeAsync(0);
    batcher.invalidate();

    const result = await caught;
    expect(result).toBeInstanceOf(Error);
    expect((result as Error).message).toContain('Values are being refreshed');
    expect(executor).not.toHaveBeenCalled();
  });

  // -----------------------------------------------------------------------
  // Bug-6914: promises must SETTLE on every path. An unsettled promise is a
  // cell stuck at #GETTING_DATA forever — invalidate() cannot reach items
  // already spliced out of `pending`, so executeGroup must reject them itself.
  // -----------------------------------------------------------------------

  it('Bug-6914: invalidation DURING an in-flight batch rejects (never orphans) the promises', async () => {
    // Executor that invalidates the batcher mid-flight — mirrors the live
    // failure where the generation-token check ran inside the execute path.
    executor.mockImplementation(async (_model, measures, singleValueFilters) => {
      batcher.invalidate();
      const results = new Map<string, number | string | null>();
      for (const measure of measures) {
        results.set(computeResultKey(measure, singleValueFilters), 42);
      }
      return completeResult(results);
    });

    const p1 = batcher.enqueue('inv', 'cost', []).catch((e: Error) => e);
    const p2 = batcher.enqueue('inv', 'revenue', []).catch((e: Error) => e);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    // Both promises SETTLE (no #GETTING_DATA hang) — as rejections, since the
    // results were computed under the pre-invalidation context.
    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1).toBeInstanceOf(Error);
    expect((r1 as Error).message).toContain('Values are being refreshed');
    expect(r2).toBeInstanceOf(Error);
    expect((r2 as Error).message).toContain('Values are being refreshed');
  });

  it('Bug-6914: executor failure after mid-flight invalidation still rejects the promises', async () => {
    executor.mockImplementation(async () => {
      batcher.invalidate();
      throw new Error('backend exploded');
    });

    const p = batcher.enqueue('inv', 'cost', []).catch((e: Error) => e);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    const result = await p;
    expect(result).toBeInstanceOf(Error);
    expect((result as Error).message).toContain('Values are being refreshed');
  });

  it('deduplicates measures within the same group', async () => {
    const p1 = batcher.enqueue('inv', 'cost', []);
    const p2 = batcher.enqueue('inv', 'cost', []);

    vi.advanceTimersByTime(60);
    await vi.runAllTimersAsync();

    const [r1, r2] = await Promise.all([p1, p2]);
    expect(r1).toBe(42);
    expect(r2).toBe(42);
    expect(executor).toHaveBeenCalledTimes(1);
  });

  // -----------------------------------------------------------------------
  // WRONG-NUMBERS GUARD: same measure, same column, different member values
  // -----------------------------------------------------------------------

  describe('multi-member fan-out (wrong-numbers guard)', () => {
    it('N cells x same measure x different members each get their own value', async () => {
      // Simulate TESSALLITE.MEMBERVALUE("inv","cost","region","EU"),
      //          TESSALLITE.MEMBERVALUE("inv","cost","region","US"),
      //          TESSALLITE.MEMBERVALUE("inv","cost","region","APAC")
      //
      // These share the same shape key (model=inv, filterColumns=[region])
      // but have DIFFERENT filter values. The batcher must issue a GROUP BY
      // query with region as a dimension and fan each cell its own row.
      executor.mockImplementation(
        async (_model, _measures, _singleFilters, dimensionColumns, filterValueSets) => {
          // Verify the executor receives dimensionColumns = ['region']
          // and filterValueSets with region -> {EU, US, APAC}.
          expect(dimensionColumns).toEqual(['region']);
          expect(filterValueSets.get('region')).toEqual(new Set(['EU', 'US', 'APAC']));

          // Simulate a multi-row response (one row per member).
          const results = new Map<string, number | string | null>();
          results.set(computeResultKey('cost', [['region', 'EU']]), 100);
          results.set(computeResultKey('cost', [['region', 'US']]), 200);
          results.set(computeResultKey('cost', [['region', 'APAC']]), 300);
          return completeResult(results);
        },
      );

      const pEU   = batcher.enqueue('inv', 'cost', [['region', 'EU']]);
      const pUS   = batcher.enqueue('inv', 'cost', [['region', 'US']]);
      const pAPAC = batcher.enqueue('inv', 'cost', [['region', 'APAC']]);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      // Each cell MUST get its own member's value — never another member's.
      expect(await pEU).toBe(100);
      expect(await pUS).toBe(200);
      expect(await pAPAC).toBe(300);

      // Only one executor call for all three (batched).
      expect(executor).toHaveBeenCalledTimes(1);
    });

    it('returns null for a member absent from the result', async () => {
      executor.mockImplementation(async () => {
        const results = new Map<string, number | string | null>();
        // Only EU and US are in the result; APAC is absent.
        results.set(computeResultKey('cost', [['region', 'EU']]), 100);
        results.set(computeResultKey('cost', [['region', 'US']]), 200);
        return completeResult(results);
      });

      const pEU   = batcher.enqueue('inv', 'cost', [['region', 'EU']]);
      const pUS   = batcher.enqueue('inv', 'cost', [['region', 'US']]);
      const pAPAC = batcher.enqueue('inv', 'cost', [['region', 'APAC']]);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      expect(await pEU).toBe(100);
      expect(await pUS).toBe(200);
      expect(await pAPAC).toBeNull(); // absent = null -> #N/A with reason
    });

    it('recovers only the missing pairs after a capped grouped response', async () => {
      executor.mockImplementation(async (_model, _measures, _single, _dims, valueSets) => {
        const requested = [...(valueSets.get('row_key') ?? [])];
        const firstCall = executor.mock.calls.length === 1;
        const served = firstCall ? requested.slice(0, 5) : requested;
        const values = new Map<string, number | string | null>();
        for (const key of served) {
          values.set(
            computeResultKey('amount', [['row_key', key], ['column_key', key]]),
            Number(key),
          );
        }
        return { values, complete: !firstCall };
      });

      const pending = Array.from({ length: 10 }, (_, index) => {
        const key = String(index);
        return batcher.enqueue(
          'demo',
          'amount',
          [['row_key', key], ['column_key', key]],
        );
      });

      const results = Promise.allSettled(pending);
      await vi.runAllTimersAsync();

      expect(await results).toEqual(
        pending.map((_, value) => ({ status: 'fulfilled', value })),
      );
      // One capped request, then two smaller governed recovery requests for
      // the five unresolved requested pairs.
      expect(executor).toHaveBeenCalledTimes(3);
      expect(executor.mock.calls.slice(1).flatMap(call => [...call[4].get('row_key')!]).sort())
        .toEqual(['5', '6', '7', '8', '9']);
    });

    it('keeps the original executor through subdivision and settles both halves on invalidation', async () => {
      let active: BatchExecutor = executor;
      batcher = new FunctionBatcher(async () => ({ key: 'shared', execute: active }));
      const capped = { values: new Map(), complete: false };
      const replacement = vi.fn().mockResolvedValue(completeResult(new Map()));
      executor.mockImplementationOnce(async () => {
        active = replacement;
        return capped;
      }).mockImplementation(async () => {
        batcher.invalidate();
        return capped;
      });

      const results = Promise.allSettled(['EU', 'US', 'APAC', 'UK'].map(region =>
        batcher.enqueue('demo', 'amount', [['region', region]])));
      await vi.runAllTimersAsync();

      for (const outcome of await results) {
        expect(outcome).toMatchObject({ status: 'rejected', reason: new Error(CELL_MESSAGES.batcherInvalidated) });
      }
      expect(executor).toHaveBeenCalledTimes(2);
      expect(replacement).not.toHaveBeenCalled();
    });

    it('R7-03: irreducibly incomplete cells reject instead of becoming null', async () => {
      executor.mockResolvedValue({ values: new Map(), complete: false });

      const first = batcher.enqueue('demo', 'amount', [['region', 'EU']])
        .catch((error: Error) => error);
      const second = batcher.enqueue('demo', 'amount', [['region', 'US']])
        .catch((error: Error) => error);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      const outcomes = await Promise.all([first, second]);
      expect(outcomes).toHaveLength(2);
      for (const outcome of outcomes) {
        expect(outcome).toBeInstanceOf(Error);
        expect((outcome as Error).message).toContain('result was incomplete');
      }
      expect(executor).toHaveBeenCalledTimes(3);
    });

    it('returns distinct values for case-sensitive members in the same batch', async () => {
      executor.mockResolvedValue(completeResult(new Map([
        [computeResultKey('cost', [['region', 'EU']]), 100],
        [computeResultKey('cost', [['region', 'eu']]), 999],
      ])));

      const upper = batcher.enqueue('inv', 'cost', [['region', 'EU']]);
      const lower = batcher.enqueue('inv', 'cost', [['region', 'eu']]);
      await vi.runAllTimersAsync();

      await expect(Promise.all([upper, lower])).resolves.toEqual([100, 999]);
      expect(executor).toHaveBeenCalledOnce();
    });

    it('retries coalesced cells when a complete grouped result uses different date serialization', async () => {
      executor.mockImplementation(async (_model, _measures, singleFilters, dimensions) => {
        if (dimensions.length) return completeResult(new Map([
          [computeResultKey('rev', [['d', '2024-01-15T00:00:00']]), 777],
          [computeResultKey('rev', [['d', '2024-02-20T00:00:00']]), 888],
        ]));
        const value = singleFilters[0][1] === '2024-01-15' ? 777 : 888;
        return completeResult(new Map([[computeResultKey('rev', singleFilters), value]]));
      });

      const january = batcher.enqueue('inv', 'rev', [['d', '2024-01-15']]);
      const duplicate = batcher.enqueue('inv', 'rev', [['d', '2024-01-15']]);
      const february = batcher.enqueue('inv', 'rev', [['d', '2024-02-20']]);
      await vi.runAllTimersAsync();

      await expect(Promise.all([january, duplicate, february])).resolves.toEqual([777, 777, 888]);
      expect(executor).toHaveBeenCalledTimes(3);
    });

    it('handles mixed single-value and multi-value filter columns', async () => {
      // region has one value (single-value filter), year has multiple (dimension).
      executor.mockImplementation(async () => {
        const results = new Map<string, number | string | null>();
        results.set(computeResultKey('cost', [['region', 'EU'], ['year', '2024']]), 10);
        results.set(computeResultKey('cost', [['region', 'EU'], ['year', '2025']]), 20);
        return completeResult(results);
      });

      const p2024 = batcher.enqueue('inv', 'cost', [['region', 'EU'], ['year', '2024']]);
      const p2025 = batcher.enqueue('inv', 'cost', [['region', 'EU'], ['year', '2025']]);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      expect(await p2024).toBe(10);
      expect(await p2025).toBe(20);
      expect(executor).toHaveBeenCalledTimes(1);
    });

    it('keeps NULL selections out of IN lists and resolves them with IS NULL', async () => {
      executor.mockImplementation(async (_model, _measures, singleFilters, dimensions, filterValueSets) => {
        const results = new Map<string, number | string | null>();
        if (dimensions.length > 0) {
          expect(dimensions).toEqual(['region']);
          expect([...filterValueSets.get('region') ?? []]).not.toContain(null);
          results.set(computeResultKey('cost', [['region', '']]), 20);
          results.set(computeResultKey('cost', [['region', 'null']]), 30);
        } else {
          expect(singleFilters).toEqual([['region', null]]);
          results.set(computeResultKey('cost', [['region', null]]), 10);
        }
        return completeResult(results);
      });

      const nullSelection = batcher.enqueue('inv', 'cost', [['region', null]]);
      const empty = batcher.enqueue('inv', 'cost', [['region', '']]);
      const literal = batcher.enqueue('inv', 'cost', [['region', 'null']]);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      expect(await Promise.all([nullSelection, empty, literal])).toEqual([10, 20, 30]);
      expect(executor).toHaveBeenCalledTimes(2);
    });

    it('same filter value = single-value filter, not dimension', async () => {
      // All invocations have region=EU — this should NOT become a dimension.
      executor.mockImplementation(
        async (_model, _measures, singleFilters, dimensionColumns) => {
          expect(dimensionColumns).toEqual([]);
          expect(singleFilters).toEqual([['region', 'EU']]);
          const results = new Map<string, number | string | null>();
          results.set(computeResultKey('cost', [['region', 'EU']]), 42);
          results.set(computeResultKey('revenue', [['region', 'EU']]), 99);
          return completeResult(results);
        },
      );

      const p1 = batcher.enqueue('inv', 'cost', [['region', 'EU']]);
      const p2 = batcher.enqueue('inv', 'revenue', [['region', 'EU']]);

      vi.advanceTimersByTime(60);
      await vi.runAllTimersAsync();

      expect(await p1).toBe(42);
      expect(await p2).toBe(99);
      expect(executor).toHaveBeenCalledTimes(1);
    });
  });
});
