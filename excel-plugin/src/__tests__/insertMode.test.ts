/** How inserted values are written (live or static) is remembered per machine. */
import { describe, it, expect, beforeEach } from 'vitest';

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

beforeEach(() => {
  Object.keys(mockStorage).forEach(k => delete mockStorage[k]);
  stubOfficeRuntime();
});

describe('insert mode storage', () => {
  it('getInsertMode returns live when unset', async () => {
    const { getInsertMode } = await import('../utils/storage');
    const mode = await getInsertMode();
    expect(mode).toBe('live');
  });

  it('setInsertMode persists and getInsertMode reads back', async () => {
    const { getInsertMode, setInsertMode } = await import('../utils/storage');
    await setInsertMode('static');
    expect(await getInsertMode()).toBe('static');
    await setInsertMode('live');
    expect(await getInsertMode()).toBe('live');
  });

  it('getInsertMode returns live for invalid stored value', async () => {
    mockStorage['tessallite_insert_mode'] = 'invalid_value';
    const { getInsertMode } = await import('../utils/storage');
    const mode = await getInsertMode();
    expect(mode).toBe('live');
  });
});
