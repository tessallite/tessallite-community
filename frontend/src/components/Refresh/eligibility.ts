/**
 * The statuses admitted by the refresh screens: built and building aggregates,
 * plus "invalid" ones, which a full rebuild re-validates and returns to service
 * (Bug-11572, matching the scheduler sweep and model-batch refresh).
 */
const REBUILDABLE_STATUSES = new Set(["fresh", "stale", "invalidating", "failed", "pending", "invalid"]);

export function isAggregateRebuildable(aggregate: { status: string }): boolean {
  return REBUILDABLE_STATUSES.has(aggregate.status);
}
