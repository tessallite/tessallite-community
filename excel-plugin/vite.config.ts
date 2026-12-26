import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { fileURLToPath } from 'url';
import { dirname, resolve } from 'path';
import { readFileSync } from 'fs';
import { resolveViteDevCerts } from './scripts/install-certs.mjs';
import { pluginOutput } from './scripts/testProfileGuard.mjs';
import { resolveTestProfileDefinition } from './scripts/testProfileDefinition.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));

// TEST PROFILE build (harness deliverable (d)). Refused outright on a release
// target — see scripts/testProfileGuard.mjs and src/testProfile.ts. `null` in
// every ordinary build, so the whole preset-sign-in path is eliminated.
const output = pluginOutput(process.env, __dirname);
const testProfile = output.testProfileEnabled ? resolveTestProfileDefinition(process.env, __dirname) : null;

// The release producer injects the root VERSION value into container builds.
// A source checkout reads that same authority; package.json identifies npm only.
const pluginVersion = process.env.VITE_TESSALLITE_VERSION
  || readFileSync(resolve(__dirname, '../../VERSION'), 'utf8').trim();

// Share the deployment's CA and leaf. Keep existing developer certificates
// usable until that developer runs certs:install, and validate key match,
// expiry, SANs, and CA chain before selecting a candidate directory (Bug-11431).
export default defineConfig(({ command } = { command: 'serve', mode: 'development' }) => {
  const devCerts = command === 'build' ? undefined : resolveViteDevCerts();
  return {
    plugins: [react(), ...(output.plugins ?? [])],
    base: process.env.VITE_BASE_PATH || '/excel-plugin/',
    define: {
      __TESSALLITE_TEST_PROFILE__: JSON.stringify(testProfile),
      __TESSALLITE_PLUGIN_VERSION__: JSON.stringify(pluginVersion),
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
        'dompurify',
        // Bug-7736: shared-ui's imports must bundle the add-in's own copy of
        // these singletons; a second copy breaks shared state and the query
        // cache.
        '@tanstack/react-query',
        'zustand',
        'echarts',
        'react-markdown',
        'remark-gfm',
      ],
    },
    server: {
      port: 3001,
      strictPort: true,
      ...(devCerts ? { https: devCerts } : {}),
      proxy: {
        '/api': {
          target: 'http://localhost:3000',
          changeOrigin: true,
          secure: false,
          rewrite: (path: string) => {
            if (/\/api\/v1\/projects\/[^/]+\/agent/.test(path)) {
              return '/agent' + path;
            }
            return path;
          },
        },
        '/health': {
          target: 'http://localhost:8001',
          changeOrigin: true,
          secure: false,
        },
      },
    },
    preview: {
      port: 3443,
      strictPort: true,
      ...(devCerts ? { https: devCerts } : {}),
    },
    build: {
      ...output.build,
      emptyOutDir: true,
      rollupOptions: {
        input: {
          main: resolve(__dirname, 'index.html'),
          'chart-dialog': resolve(__dirname, 'chart-dialog.html'),
        },
      },
    },
  };
});
