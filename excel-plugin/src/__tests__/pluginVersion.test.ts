// @vitest-environment node
/**
 * Display and newly inserted provenance share the product release identity.
 * Office manifests use the numeric core plus an ordering fourth part.
 */
import { describe, it, expect } from 'vitest';
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { execFileSync, spawnSync } from 'node:child_process';
import { loadConfigFromFile } from 'vite';
import { PLUGIN_VERSION } from '../version';
import { officeManifestVersion } from '@tessallite/shared-ui/utils/addinManifestVersion.mjs';
import diagnosticsSource from '../components/Settings/DiagnosticsPanel.tsx?raw';
import useExcelSource from '../hooks/useExcel.ts?raw';
import headerSource from '../components/Shell/AppHeader.tsx?raw';
import stringsSource from '../i18n/strings.ts?raw';

const productVersion = readFileSync(resolve(__dirname, '../../../../VERSION'), 'utf8').trim();

const manifestOrder = (v: string) => officeManifestVersion(v).split('.').map(Number);
const isAscending = (a: number[], b: number[]) => {
  const i = a.findIndex((part, idx) => part !== b[idx]);
  return i >= 0 && a[i] < b[i];
};

describe('Office manifest version order (Bug-11477)', () => {
  it('raises the manifest version at every step from internal build to candidates to stable to the next core', () => {
    const sequence = ['1.9.9', '2.0.0-dev.abc123', '2.0.0-rc.1', '2.0.0-rc.2', '2.0.0-rc.10', '2.0.0', '2.0.1-rc.1', '2.0.1'];
    for (let i = 1; i < sequence.length; i += 1) {
      expect(isAscending(manifestOrder(sequence[i - 1]), manifestOrder(sequence[i])), `${sequence[i - 1]} -> ${sequence[i]}`)
        .toBe(true);
    }
  });

  it('keeps build metadata out of the order and refuses versions Office cannot order', () => {
    expect(officeManifestVersion('2.0.0+build.7')).toBe(officeManifestVersion('2.0.0'));
    expect(officeManifestVersion('2.0.0-rc.3+build.7')).toBe('2.0.0.3');
    // Bug-11567: a commit hash has no order, so internal builds of one core
    // share one manifest version; the README documents re-adding the add-in.
    expect(officeManifestVersion('2.0.0-dev.def456')).toBe(officeManifestVersion('2.0.0-dev.abc123'));
    expect(() => officeManifestVersion('2.0.0-rc.0')).toThrow();
    expect(() => officeManifestVersion('2.0.0-rc.9999')).toThrow();
    expect(() => officeManifestVersion('')).toThrow();
  });
});

describe('the add-in uses the product release version', () => {
  it('PLUGIN_VERSION uses the injected release version or root VERSION', () => {
    expect(PLUGIN_VERSION).toBe(process.env.VITE_TESSALLITE_VERSION || productVersion);
  });

  it.each([
    ['DiagnosticsPanel.tsx', diagnosticsSource],
    ['useExcel.ts', useExcelSource],
    ['AppHeader.tsx', headerSource],
  ])('%s carries no hard-coded version literal', (_name, source) => {
    expect(source).not.toMatch(/['"]\d+\.\d+\.\d+['"]/);
    expect(source).toContain('PLUGIN_VERSION');
  });

  it('injects a distinctive full build version and maps it consistently into generated Office manifests', async () => {
    const fullVersion = '9.7.3-rc.4';
    const oldVersion = process.env.VITE_TESSALLITE_VERSION;
    const output = mkdtempSync(join(tmpdir(), 'group14-manifest-'));
    const checkout = join(output, 'checkout # % with spaces');
    try {
      // Exercise filesystem paths that need URL encoding, as on Windows too.
      for (const file of [
        'VERSION',
        'tessallite/excel-plugin/scripts/generate-manifest.sh',
        'tessallite/excel-plugin/manifest.xml.template',
        'tessallite/excel-plugin/public/functions.json.template',
        'tessallite/shared-ui/src/utils/addinManifestVersion.mjs',
      ]) {
        const target = join(checkout, file);
        mkdirSync(dirname(target), { recursive: true });
        copyFileSync(resolve(__dirname, '../../../..', file), target);
      }
      process.env.VITE_TESSALLITE_VERSION = fullVersion;
      const loaded = await loadConfigFromFile(
        { command: 'build', mode: 'production' }, resolve(__dirname, '../../vite.config.ts'),
      );
      expect(loaded?.config.define?.__TESSALLITE_PLUGIN_VERSION__).toBe(JSON.stringify(fullVersion));
      execFileSync('sh', [join(checkout, 'tessallite/excel-plugin/scripts/generate-manifest.sh'), 'https://version.example'], {
        env: { ...process.env, PLUGIN_OUTPUT_DIR: output },
      });
      const generated = readFileSync(join(output, 'manifest.xml'), 'utf8');
      expect(generated).toContain('<Version>9.7.3.4</Version>');
      expect(generated).toContain('https://version.example/excel-plugin/functions.iife.js');
      expect(generated).not.toContain('${PLUGIN_');
      // The deployed metadata comes from the template: every function must accept
      // the same operands as the metadata the add-in is developed and tested with.
      const declared = (path: string) => (JSON.parse(readFileSync(path, 'utf8')).functions as Record<string, unknown>[])
        .map(entry => ({ ...entry, helpUrl: undefined }));
      expect(declared(join(output, 'functions.json')))
        .toEqual(declared(resolve(__dirname, '../../public/functions.json')));
      // Public addresses are machine names: an IP address is accepted but warned about.
      const ipRun = spawnSync('sh', [join(checkout, 'tessallite/excel-plugin/scripts/generate-manifest.sh'), 'https://10.1.2.3:3443'], {
        env: { ...process.env, PLUGIN_OUTPUT_DIR: output }, encoding: 'utf8',
      });
      expect(ipRun.status).toBe(0);
      expect(ipRun.stderr).toContain('WARN: PLUGIN_BASE_URL uses an IP address (10.1.2.3)');
      expect(stringsSource).not.toMatch(/Excel plugin v\d/);
      expect(readFileSync(resolve(__dirname, '../../manifest.xml'), 'utf8'))
        .toContain(`<Version>${officeManifestVersion(productVersion)}</Version>`);
    } finally {
      if (oldVersion === undefined) delete process.env.VITE_TESSALLITE_VERSION;
      else process.env.VITE_TESSALLITE_VERSION = oldVersion;
      rmSync(output, { recursive: true, force: true });
    }
  });
});
