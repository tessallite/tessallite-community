// @vitest-environment node
import { randomUUID } from 'node:crypto';
import { resolve } from 'node:path';
import { resolveConfig } from 'vite';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RELEASE_MARKER_VARS, TEST_PROFILE_FLAG } from '../../scripts/testProfileGuard.mjs';

const root = resolve(__dirname, '../..');

function outputs() {
  return Promise.all(['vite.config.ts', 'vite.config.functions.ts'].map(async file => {
    const config = await resolveConfig({
      root, configFile: resolve(root, file), mode: 'production',
    }, 'build');
    return resolve(config.root, config.build.outDir);
  }));
}

afterEach(() => vi.unstubAllEnvs());

describe('add-in build destinations', () => {
  it('keeps ordinary pane and functions builds together, including custom output', async () => {
    vi.stubEnv(TEST_PROFILE_FLAG, undefined);
    vi.stubEnv('VITE_OUT_DIR', undefined);
    const dist = resolve(root, 'dist');
    expect(await outputs()).toEqual([dist, dist]);
    vi.stubEnv('VITE_OUT_DIR', 'preview');
    const preview = resolve(root, 'preview');
    expect(await outputs()).toEqual([preview, preview]);
  });

  it('isolates both test bundles even with a deployment output in the environment', async () => {
    for (const key of RELEASE_MARKER_VARS) vi.stubEnv(key, undefined);
    vi.stubEnv('PLUGIN_BASE_URL', undefined);
    vi.stubEnv(TEST_PROFILE_FLAG, '1');
    vi.stubEnv('TESS_HARNESS_SERVER_URL', 'https://localhost');
    vi.stubEnv('TESS_HARNESS_TENANT', 'tenant');
    vi.stubEnv('TESS_HARNESS_EMAIL', 'reader@example.test');
    vi.stubEnv('TESS_HARNESS_PASSWORD', randomUUID());
    vi.stubEnv('VITE_OUT_DIR', undefined);
    const isolated = resolve(root, 'dist-test-profile');
    expect(await outputs()).toEqual([isolated, isolated]);
    vi.stubEnv('VITE_OUT_DIR', 'dist');
    expect(await outputs()).toEqual([isolated, isolated]);
    await expect(resolveConfig({
      root, configFile: resolve(root, 'vite.config.ts'), build: { outDir: 'dist' },
    }, 'build')).rejects.toThrow(/dedicated/);
  });
});
