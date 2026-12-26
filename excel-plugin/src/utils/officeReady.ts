/**
 * Bug-13213: the pane renders on a fallback timer when Office.onReady is slow,
 * and an OfficeRuntime.storage read issued before Office is ready can never
 * settle -- the pane then waits on it forever. Startup reads go through
 * here: they wait for Office (bounded), and a read that does not settle is
 * retried once, because a fresh read on the same page answers at once.
 */

let markReady: () => void = () => undefined;
const ready = new Promise<void>((resolve) => { markReady = resolve; });

/** Called by main.tsx from Office.onReady, or at once when there is no Office host. */
export function markOfficeReady(): void {
  markReady();
}

function settlesWithin<T>(promise: Promise<T>, ms: number): Promise<{ done: true; value: T } | { done: false }> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => resolve({ done: false }), ms);
    promise.then(
      (value) => { clearTimeout(timer); resolve({ done: true, value }); },
      (err) => { clearTimeout(timer); reject(err); },
    );
  });
}

/**
 * Run a startup storage read once Office is ready (waiting at most
 * `readyWaitMs`), retrying once if it has not settled after `attemptMs`.
 * Rejects when neither attempt settles, so the caller can fail visibly.
 */
export async function startupRead<T>(
  read: () => Promise<T>,
  { readyWaitMs = 10_000, attemptMs = 5_000 } = {},
): Promise<T> {
  await settlesWithin(ready, readyWaitMs);
  for (let attempt = 0; attempt < 2; attempt++) {
    const outcome = await settlesWithin(read(), attemptMs);
    if (outcome.done) return outcome.value;
    console.warn(`[Tessallite] startup storage read did not answer within ${attemptMs} ms (attempt ${attempt + 1})`);
  }
  throw new Error('Excel did not answer the add-in storage read at startup');
}
