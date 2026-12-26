import { describe, it, expect, vi, afterEach } from 'vitest';

// Bug-13213: the pane's startup storage read must never leave it spinning.
describe('startupRead', () => {
  afterEach(() => { vi.useRealTimers(); vi.resetModules(); });

  async function load() {
    vi.resetModules();
    return import('../utils/officeReady');
  }

  it('waits for Office.onReady before the first read', async () => {
    const { startupRead, markOfficeReady } = await load();
    const read = vi.fn(async () => 'stored');
    const pending = startupRead(read, { readyWaitMs: 1_000, attemptMs: 1_000 });
    await Promise.resolve();
    expect(read).not.toHaveBeenCalled();
    markOfficeReady();
    await expect(pending).resolves.toBe('stored');
    expect(read).toHaveBeenCalledTimes(1);
  });

  it('retries a read that never settles, and returns the fresh answer', async () => {
    vi.useFakeTimers();
    const { startupRead, markOfficeReady } = await load();
    markOfficeReady();
    const read = vi.fn()
      .mockReturnValueOnce(new Promise(() => undefined))
      .mockResolvedValueOnce('stored');
    const pending = startupRead(read, { attemptMs: 5_000 });
    await vi.advanceTimersByTimeAsync(5_000);
    await expect(pending).resolves.toBe('stored');
    expect(read).toHaveBeenCalledTimes(2);
  });

  it('rejects when neither attempt settles, so the pane can leave the spinner', async () => {
    vi.useFakeTimers();
    const { startupRead, markOfficeReady } = await load();
    markOfficeReady();
    const read = vi.fn(() => new Promise<string>(() => undefined));
    const pending = startupRead(read, { attemptMs: 5_000 });
    const outcome = expect(pending).rejects.toThrow(/storage read/);
    await vi.advanceTimersByTimeAsync(10_000);
    await outcome;
  });
});
