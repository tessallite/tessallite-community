import { defineConfig } from 'vite';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import { pluginOutput } from './scripts/testProfileGuard.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));

const output = pluginOutput(process.env, __dirname);

export default defineConfig({
  plugins: output.plugins,
  base: '/excel-plugin/',
  resolve: {
    alias: {
      '@tessallite/shared-ui': resolve(__dirname, '../shared-ui/src'),
    },
  },
  build: {
    ...output.build,
    emptyOutDir: false,
    lib: {
      entry: resolve(__dirname, 'src/functions.ts'),
      name: 'TessalliteFunctions',
      formats: ['iife'],
      fileName: () => 'functions.iife.js',
    },
  },
});
