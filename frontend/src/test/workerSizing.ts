/**
 * Bug-8863 — how many vitest workers this suite may use.
 *
 * Extracted from `vitest.config.ts` so the arithmetic is unit-testable without
 * reading `node:os`. See `workerSizing.test.ts` for the properties it must hold.
 */

/**
 * Vitest 4.1's default worker count in run (non-watch) mode.
 *
 * Source of truth: `node_modules/vitest/dist/chunks/cli-api.*.js`, `getDefaultThreadsCount`:
 *   const threadsCount = ctx.config.watch
 *     ? Math.max(Math.floor(numCpus / 2), 1)
 *     : Math.max(numCpus - 1, 1);
 *
 * It is `cores - 1`, NOT `cores` — vitest already leaves one core for the
 * orchestrator. Getting this constant wrong is how the first version of this
 * cap ended up *raising* parallelism on every machine except the one it was
 * measured on.
 */
export function vitestDefaultMaxThreads(cores: number): number {
  return Math.max(cores - 1, 1);
}

/**
 * Memory budget per worker, in GiB.
 *
 * A worker in this suite is expensive in MEMORY, not just CPU: each test file
 * builds its own jsdom environment and re-executes the app's module graph.
 * Measured peak was ~2.0 GiB RSS across 8 workers (~250 MB each); the rest of
 * the budget is headroom for the jsdom heap churn that makes an
 * under-provisioned box swap rather than test.
 *
 * The value is calibrated, not derived: 1.75 is the budget that reproduces the
 * worker count actually measured as good (4) on the 8-core / 7.5 GiB box where
 * the non-determinism was diagnosed.
 */
export const WORKER_MEMORY_BUDGET_GIB = 1.75;

/**
 * Worker count for the frontend suite.
 *
 * Defaults to at most four workers, further bounded by CPU and available memory.
 * Explicit operator overrides remain available for a particular runner.
 *
 * Measured on the 8-core / 7.5 GiB box, same code, same suite:
 *   7 workers (vitest default): tests 410-548s, collect 374-494s, env 200-263s,
 *                               slowest single test 16.3s
 *   4 workers (this cap):       tests 294-318s, collect 273-322s, env 148-167s,
 *                               slowest single test 8.7-9.5s
 * Fewer workers did MORE useful work per unit of wall clock and cut the
 * slow-test tail by ~1.7x.
 *
 * The caller supplies the smaller of host and container memory. An explicit
 * override is a positive integer tuning choice; the default cap only reduces
 * Vitest's worker count.
 */
export function effectiveMemoryBytes(
  hostBytes: number,
  constrainedBytes: number,
  readLimit: (path: string) => string,
): number {
  const limits = [hostBytes, constrainedBytes];
  for (const path of ["/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"]) {
    try {
      const raw = readLimit(path).trim();
      if (raw === "max") continue;
      const value = Number(raw);
      if (Number.isSafeInteger(value) && value > 0) limits.push(value);
    } catch {
      // The other cgroup version or a non-Linux host may have no such file.
    }
  }
  return Math.min(...limits);
}

export function computeMaxTestThreads(
  cores: number, totalBytes: number, override?: string,
): number {
  if (override) {
    const workers = Number(override);
    if (!Number.isSafeInteger(workers) || workers < 1) {
      throw new Error("TESSALLITE_VITEST_MAX_THREADS must be a positive integer");
    }
    return workers;
  }
  const memoryBudgetedWorkers = Math.floor(
    totalBytes / 2 ** 30 / WORKER_MEMORY_BUDGET_GIB,
  );
  return Math.max(
    1,
    Math.min(4, vitestDefaultMaxThreads(cores), memoryBudgetedWorkers),
  );
}
