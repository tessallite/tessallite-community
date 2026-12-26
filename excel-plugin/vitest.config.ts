import { defineConfig } from 'vitest/config';
import { fileURLToPath } from 'url';
import { dirname, resolve } from 'path';
import { readFileSync } from 'fs';
import { availableParallelism, totalmem } from 'node:os';
// Bug-12184: same worker sizing as the web app (Bug-8863); one owner for the policy.
import { computeMaxTestThreads } from '../frontend/src/test/workerSizing';

const __dirname = dirname(fileURLToPath(import.meta.url));

export default defineConfig({
  // Same release-version producer as vite.config.ts.
  define: {
    __TESSALLITE_PLUGIN_VERSION__: JSON.stringify(
      process.env.VITE_TESSALLITE_VERSION
        || readFileSync(resolve(__dirname, '../../VERSION'), 'utf8').trim(),
    ),
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
      '@tessallite/shared-ui': resolve(__dirname, '../shared-ui/src'),
    },
    dedupe: [
      'react',
      'react-dom',
      '@mui/material',
      '@mui/icons-material',
      '@tanstack/react-query',
      'zustand',
      'dompurify',
      'react-markdown',
      'remark-gfm',
      'echarts',
    ],
  },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.ts', 'src/**/*.test.tsx'],
    setupFiles: ['./src/__tests__/setup.ts'],
    globals: true,
    // Bug-12184: the web app's Bug-8863 policy. Under full-suite parallel load
    // dialog-driving tests ran 4-5x their isolated time (ZoneMappingGrid's first
    // case 1.2s alone, past 5s in the full run), so the 5000 ms default made the
    // result depend on machine load. Nothing hangs; see frontend/vitest.config.ts.
    maxWorkers: Number(process.env.TESSALLITE_VITEST_MAX_THREADS)
      || computeMaxTestThreads(availableParallelism(), totalmem()),
    testTimeout: 30000,
    hookTimeout: 30000,
    teardownTimeout: 30000,
  },
});
