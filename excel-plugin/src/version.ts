/**
 * The product release version, injected from root VERSION by the build via
 * `vite.config.ts` (and `vitest.config.ts`) as `__TESSALLITE_PLUGIN_VERSION__`.
 * The single source for the brand, Diagnostics and the provenance metadata
 * written with every inserted table, chart and pivot.
 */
declare const __TESSALLITE_PLUGIN_VERSION__: string | undefined;

export const PLUGIN_VERSION: string =
  typeof __TESSALLITE_PLUGIN_VERSION__ === 'string' && __TESSALLITE_PLUGIN_VERSION__
    ? __TESSALLITE_PLUGIN_VERSION__
    : 'unknown';
