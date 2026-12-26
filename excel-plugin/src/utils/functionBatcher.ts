/**
 * Coalescing batcher for TESSALLITE.* custom functions (Phase A).
 *
 * A sheet with 200 TESSALLITE.VALUE() cells must not issue 200 REST calls.
 * This module collects invocations for ~50 ms, groups them by (execution scope, model,
 * filter-column-shape), issues one plugin-protocol query per group, and fans
 * results back out to the pending promises.
 *
 * WRONG-NUMBERS GUARD: when multiple invocations share the same filter COLUMN
 * but different VALUES (e.g., region=EU vs region=US), the query includes the
 * filter column as a dimension (GROUP BY), returning one row per member value.
 * Each invocation's promise receives its own row's value — never another
 * member's number.
 *
 * Pure + side-effect-free (apart from the timer). The actual REST call is
 * injected via `createExecutor` so the batcher is unit-testable without a
 * running server.
 */

import { CELL_MESSAGES } from './cellMessages';
import batching from './functionBatching.json';

/** A governed query refusal that may apply to only part of a measure batch. */
export class MeasureRefusal extends Error {}

export type FormulaMember = string | number | null;
export type FormulaFilter = [string, FormulaMember];

/** A single pending invocation waiting to be batched. */
interface PendingInvocation {
  binding: ExecutionBinding;
  model: string;
  measure: string;
  /** Filter pairs as [column, value] tuples; empty array = no filters. */
  filters: FormulaFilter[];
  resolve: (value: number | string | null) => void;
  reject: (error: Error) => void;
}

/** Group calls by model and filter columns, independent of pair order. */
export function computeShapeKey(model: string, filters: FormulaFilter[]): string {
  return JSON.stringify([model, filters.map(([column, value]) => JSON.stringify([column, typeof value])).sort()]);
}

/** Preserve the exact filter spelling and tuple boundaries during fan-out. */
function encodePairs(pairs: FormulaFilter[]): string {
  return JSON.stringify([...pairs].sort(([leftColumn, leftValue], [rightColumn, rightValue]) => {
    if (leftColumn !== rightColumn) return leftColumn < rightColumn ? -1 : 1;
    const left = JSON.stringify(leftValue);
    const right = JSON.stringify(rightValue);
    return left < right ? -1 : left > right ? 1 : 0;
  }));
}

export function computeResultKey(measure: string, filters: FormulaFilter[]): string {
  return `${measure}::${encodePairs(filters)}`;
}

/** Run every item, a few at a time. */
async function runBounded<T>(items: Iterable<T>, run: (item: T) => Promise<void>): Promise<void> {
  const queue = items[Symbol.iterator]();
  await Promise.all(Array.from({ length: batching.maxConcurrentRequests }, async () => {
    for (let next = queue.next(); !next.done; next = queue.next()) await run(next.value);
  }));
}

/** Collect the calls that ask for the same members, in sheet order. */
function byMembers(group: PendingInvocation[]): PendingInvocation[][] {
  const sets = new Map<string, PendingInvocation[]>();
  for (const invocation of group) {
    const key = encodePairs(invocation.filters);
    const same = sets.get(key);
    if (same) same.push(invocation);
    else sets.set(key, [invocation]);
  }
  return [...sets.values()];
}

/** Split a group into requests of a bounded number of members on the sheet. */
function requestsOf(group: PendingInvocation[]): PendingInvocation[][] {
  const members = byMembers(group);
  const requests: PendingInvocation[][] = [];
  for (let start = 0; start < members.length; start += batching.maxMembersPerRequest) {
    requests.push(members.slice(start, start + batching.maxMembersPerRequest).flat());
  }
  return requests;
}

/**
 * The executor callback the batcher calls for each shape group.
 *
 * When `dimensionColumns` is non-empty, the executor MUST include those
 * columns as dimensions in the query so the response returns one row per
 * unique member-value tuple (GROUP BY member). The batcher fans each cell
 * its own row's value.
 *
 * `filterValueSets` provides all unique filter-value combinations for
 * the query's IN-list constraint. When only one set exists, a simple
 * equality filter suffices. When multiple sets exist, an IN filter
 * (or no filter, since the dimension is now in GROUP BY) is needed.
 */
export interface BatchExecutionResult {
  values: Map<string, number | string | null | Error>;
  /** False when the server withheld rows at its response cap. */
  complete: boolean;
}

export type BatchExecutor = (
  model: string,
  measures: string[],
  filters: FormulaFilter[],
  dimensionColumns: string[],
  filterValueSets: Map<string, Set<FormulaMember>>,
) => Promise<BatchExecutionResult>;

interface ExecutionBinding {
  key: string;
  execute: BatchExecutor;
}

/**
 * A coalescing batcher instance. Create one per custom-functions runtime
 * (typically a module-level singleton). Not shared with the taskpane.
 */
export class FunctionBatcher {
  private pending: PendingInvocation[] = [];
  private timer: ReturnType<typeof setTimeout> | null = null;
  private readonly coalesceMs: number;

  /**
   * A generation counter that increments on every `invalidate()` call.
   * Batches captured before an invalidation are stale: their results are
   * discarded and their promises REJECTED (Bug-6914 — every enqueued
   * invocation must settle; an unsettled promise is a cell stuck at
   * #GETTING_DATA forever).
   */
  private generation = 0;

  constructor(
    private readonly createExecutor: () => Promise<ExecutionBinding>,
    coalesceMs = batching.coalesceMs,
  ) {
    this.coalesceMs = coalesceMs;
  }

  /**
   * Enqueue a single function invocation. Returns a promise that resolves
   * with the cell value once the batch completes.
   */
  async enqueue(model: string, measure: string, filters: FormulaFilter[]): Promise<number | string | null> {
    const generation = this.generation;
    const binding = await this.createExecutor();
    if (generation !== this.generation) throw new Error(CELL_MESSAGES.batcherInvalidated);
    return new Promise<number | string | null>((resolve, reject) => {
      this.pending.push({ binding, model, measure, filters, resolve, reject });
      if (!this.timer) {
        this.timer = setTimeout(() => this.flush(), this.coalesceMs);
      }
    });
  }

  /**
   * Invalidate the batcher: any in-flight batch whose results have not yet
   * been delivered is marked stale (results silently dropped), and
   * already-queued-but-not-yet-flushed invocations are rejected so Excel
   * re-evaluates them in a fresh batch.
   */
  invalidate(): void {
    this.generation++;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    const stale = this.pending.splice(0);
    for (const inv of stale) {
      inv.reject(new Error(CELL_MESSAGES.batcherInvalidated));
    }
  }

  /** Flush all pending invocations, grouped by shape. */
  private async flush(): Promise<void> {
    this.timer = null;
    const batch = this.pending.splice(0);
    if (batch.length === 0) return;

    const capturedGeneration = this.generation;

    // Only coalesce compatible calls within the same execution scope.
    const groups = new Map<string, PendingInvocation[]>();
    for (const inv of batch) {
      const shape = computeShapeKey(inv.model, inv.filters);
      const hasRepeatedColumns = new Set(inv.filters.map(([column]) => column)).size !== inv.filters.length;
      const key = JSON.stringify([inv.binding.key, shape, hasRepeatedColumns ? encodePairs(inv.filters) : null]);
      const group = groups.get(key);
      if (group) {
        group.push(inv);
      } else {
        groups.set(key, [inv]);
      }
    }

    // Execute each group in parallel.
    const groupPromises: Promise<void>[] = [];
    for (const [, group] of groups) {
      groupPromises.push(runBounded(requestsOf(group), request =>
        this.executeGroup(request, capturedGeneration, group[0].binding.execute)));
    }
    await Promise.allSettled(groupPromises);
  }

  private async executeGroup(
    group: PendingInvocation[],
    capturedGeneration: number,
    execute: BatchExecutor,
  ): Promise<void> {
    // All recovery branches belong to this group's original execution context.
    const recover = (child: PendingInvocation[]) => this.executeGroup(child, capturedGeneration, execute);
    if (this.generation !== capturedGeneration) {
      for (const invocation of group) invocation.reject(new Error(CELL_MESSAGES.batcherInvalidated));
      return;
    }

    const model = group[0].model;

    // Collect all unique measures.
    const measureSet = new Set<string>();
    for (const inv of group) {
      measureSet.add(inv.measure);
    }
    const measures = [...measureSet];

    const filterColumns = group[0].filters.map(([column]) => column);
    const filterValueSets = new Map<string, Set<FormulaMember>>();
    const repeatedColumns = new Set(filterColumns).size !== filterColumns.length;
    if (!repeatedColumns) {
      for (const col of filterColumns) filterValueSets.set(col, new Set<FormulaMember>());
      for (const inv of group) {
        for (const [col, val] of inv.filters) filterValueSets.get(col)?.add(val);
      }
    }

    // Determine which filter columns need to become dimensions (GROUP BY).
    // A column with multiple distinct values must be in the GROUP BY so
    // the response returns one row per member value. A column with a
    // single value is a simple equality filter and does not need GROUP BY.
    // The answer can hold pairs that are not on the sheet. When they fill the
    // server's row limit, the cells still missing are asked for in halves.
    const dimensionColumns: string[] = [];
    const singleValueFilters: FormulaFilter[] = repeatedColumns ? group[0].filters : [];
    for (const [col, vals] of filterValueSets) {
      if (vals.size > 1) {
        dimensionColumns.push(col);
      } else if (vals.size === 1) {
        singleValueFilters.push([col, [...vals][0]]);
      }
    }

    try {
      const result = await execute(
        model,
        measures,
        singleValueFilters,
        dimensionColumns,
        filterValueSets,
      );

      // Bug-6914: if the batcher was invalidated while the request was in
      // flight, the results were computed under the pre-invalidation context
      // and must not be delivered — but the promises MUST still settle.
      // Silently dropping them (the old behaviour) left cells stuck at
      // #GETTING_DATA forever: these invocations were already spliced out of
      // `pending`, so invalidate() can never reach them.
      if (this.generation !== capturedGeneration) {
        const staleError = new Error(CELL_MESSAGES.batcherInvalidated);
        for (const inv of group) {
          inv.reject(staleError);
        }
        return;
      }

      // Fan complete results out immediately. A missing key means "no data"
      // only when the server says the response is complete. If a cap withheld
      // rows, retry only the unresolved invocations in smaller governed batches
      // so an existing scalar can never be converted to a false null/#N/A.
      const missing: PendingInvocation[] = [];
      for (const inv of group) {
        const resultKey = computeResultKey(inv.measure, inv.filters);
        if (result.values.has(resultKey)) {
          const value = result.values.get(resultKey)!;
          if (value instanceof Error) inv.reject(value);
          else inv.resolve(value);
        } else {
          missing.push(inv);
        }
      }

      if (missing.length === 0) return;
      if (result.complete) {
        if (dimensionColumns.length === 0) {
          for (const inv of missing) inv.resolve(null);
          return;
        }

        // Only the governed query can decide whether a different spelling
        // matches (for example a date serialization or a source collation).
        // Coalesce duplicates and bound the number of concurrent retries.
        await runBounded(byMembers(missing), recover);
        return;
      }

      if (missing.length === 1) {
        // One smaller governed request is the minimum possible recovery. If it
        // too is capped without the requested key, the recursive singleton
        // reaches this branch again; reject there instead of looping.
        if (group.length > 1) {
          await recover(missing);
          return;
        }
        missing[0].reject(new Error(CELL_MESSAGES.batchIncomplete));
        return;
      }

      // Split only unresolved invocations. Each child carries fewer requested
      // member combinations than its parent, so recovery is finite and remains
      // on the same governed plugin endpoint.
      const midpoint = Math.ceil(missing.length / 2);
      await Promise.all([
        recover(missing.slice(0, midpoint)),
        recover(missing.slice(midpoint)),
      ]);
    } catch (e) {
      // Split only semantic refusals from the governed executor. Shared
      // failures and single-measure refusals settle without another request.
      if (
        this.generation === capturedGeneration
        && e instanceof MeasureRefusal
        && measures.length > 1
      ) {
        const byMeasure = new Map<string, PendingInvocation[]>();
        for (const inv of group) {
          const measureGroup = byMeasure.get(inv.measure);
          if (measureGroup) measureGroup.push(inv);
          else byMeasure.set(inv.measure, [inv]);
        }
        await Promise.all([...byMeasure.values()].map(recover));
        return;
      }

      // Bug-6914: settle the promises on EVERY path — a generation change
      // must not swallow the rejection.
      const error = this.generation !== capturedGeneration
        ? new Error(CELL_MESSAGES.batcherInvalidated)
        : (e instanceof Error ? e : new Error(CELL_MESSAGES.batchFailed));
      for (const inv of group) {
        inv.reject(error);
      }
    }
  }

  /** The number of pending (not-yet-flushed) invocations. For testing. */
  get pendingCount(): number {
    return this.pending.length;
  }
}
