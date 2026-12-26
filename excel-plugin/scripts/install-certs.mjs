// Run as `node scripts/install-certs.mjs`. No hashbang: vite.config.ts imports
// this file and Vite's config bundler cannot parse one here (Bug-11647).
// Use the existing local TLS owner for the add-in's certificate directory.
// CERTS_DIR, CERT_DOMAINS, CERT_DAYS and CERT_RENEW_WINDOW_DAYS retain their
// install-command meaning. No live gateway files or separate CA are created.
import { spawnSync } from 'node:child_process';
import { X509Certificate, createPrivateKey } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptPath = fileURLToPath(import.meta.url);
const scriptDir = path.dirname(scriptPath);
const owner = path.resolve(scriptDir, '../../../deploy/local/generate-local-certs.sh');
const settingsResolver = path.resolve(scriptDir, '../../../deploy/local/cert_settings.py');
const gitBashLauncher = path.resolve(scriptDir, '../../../deploy/gcp/_run-git-bash.bat');
const defaultEnvFile = path.resolve(scriptDir, '../../.env');

function readCertificateSettings(envPath = process.env.TESSALLITE_ENV_FILE || defaultEnvFile) {
  if (!fs.existsSync(envPath) && !process.env.TESSALLITE_CERTS_HOST_DIR) {
    const shellDir = process.env.CERTS_DIR;
    return {
      directory: shellDir ? path.resolve(shellDir) : path.resolve(scriptDir, '../../infra/certs'),
      explicitDirectory: Boolean(shellDir),
      domains: process.env.CERT_DOMAINS,
      bash: process.env.TESSALLITE_GIT_BASH_BIN?.trim(),
      openssl: process.env.TESSALLITE_OPENSSL_BIN?.trim(),
    };
  }
  const interpreters = process.platform === 'win32'
    ? [['py', '-3'], ['python'], ['python3']]
    : [['python3'], ['python']];
  for (const [python, ...args] of interpreters) {
    const parsed = spawnSync(python,
      [...args, settingsResolver, '--env', envPath, 'json'],
      { encoding: 'utf8', windowsHide: true });
    if (parsed.status === 0) return { ...JSON.parse(parsed.stdout), python };
    if (parsed.stderr) {
      throw new Error('Could not read certificate settings. Check the Compose dotenv syntax and the deployment files.');
    }
  }
  throw new Error('Python 3 is required to read the local certificate settings.');
}

function isIpDomain(domain) {
  return domain.includes(':') || /^\d+\.\d+\.\d+\.\d+$/.test(domain);
}

export function resolveCertsDir(settings = readCertificateSettings()) {
  return settings.directory;
}

// requireCa: the shared directory's leaf must chain to its tessallite-local-ca.crt;
// legacy Office dev certificates carry no Tessallite CA (Bug-11431).
export function validateDevCertPair(dir, requiredDomains = ['localhost'], { requireCa = false } = {}) {
  const keyPath = path.join(dir, 'localhost.key');
  const crtPath = path.join(dir, 'localhost.crt');
  const hasKey = fs.existsSync(keyPath);
  const hasCrt = fs.existsSync(crtPath);
  if (!hasKey && !hasCrt) {
    return { ok: false, present: false, reason: `${dir}: certificate files not present` };
  }
  if (!hasKey || !hasCrt) {
    return { ok: false, present: true, reason: `${dir}: missing ${!hasKey ? 'localhost.key' : 'localhost.crt'}` };
  }
  let keyBytes;
  let crtBytes;
  let cert;
  let key;
  try {
    keyBytes = fs.readFileSync(keyPath);
    crtBytes = fs.readFileSync(crtPath);
    cert = new X509Certificate(crtBytes);
    key = createPrivateKey(keyBytes);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    return { ok: false, present: true, reason: `${dir}: unreadable cert/key (${msg})` };
  }
  if (!cert.checkPrivateKey(key)) {
    return { ok: false, present: true, reason: `${dir}: certificate and private key do not match` };
  }
  const now = Date.now();
  const validFrom = Date.parse(cert.validFrom);
  const validTo = Date.parse(cert.validTo);
  if (!Number.isFinite(validFrom) || !Number.isFinite(validTo) || validFrom > now || validTo <= now) {
    return { ok: false, present: true, reason: `${dir}: certificate is expired or not yet valid (validTo=${cert.validTo})` };
  }
  for (const domain of requiredDomains) {
    const matched = isIpDomain(domain) ? cert.checkIP(domain) : cert.checkHost(domain, { subject: 'never' });
    if (!matched) {
      return { ok: false, present: true, reason: `${dir}: certificate SAN does not cover ${domain}` };
    }
  }
  const caPath = path.join(dir, 'tessallite-local-ca.crt');
  if (requireCa && !fs.existsSync(caPath)) {
    return { ok: false, present: true, reason: `${dir}: tessallite-local-ca.crt not present` };
  }
  if (fs.existsSync(caPath)) {
    try {
      const ca = new X509Certificate(fs.readFileSync(caPath));
      if (Date.parse(ca.validTo) <= now || !cert.verify(ca.publicKey)) {
        return { ok: false, present: true, reason: `${dir}: certificate does not chain to valid tessallite-local-ca.crt` };
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      return { ok: false, present: true, reason: `${dir}: invalid tessallite-local-ca.crt (${msg})` };
    }
  }
  return { ok: true, key: keyBytes, cert: crtBytes, dir };
}

export function resolveViteDevCerts(options = {}) {
  const settings = readCertificateSettings(options.envFile);
  const infraDir = options.infraDir || resolveCertsDir(settings);
  const legacyDir = options.legacyDir
    || (process.env.TESSALLITE_LEGACY_CERTS_DIR ? path.resolve(process.env.TESSALLITE_LEGACY_CERTS_DIR) : null)
    || path.join(os.homedir(), '.office-addin-dev-certs');
  const customDir = settings.explicitDirectory;
  const candidates = [{ dir: infraDir, requireCa: true }];
  if (!customDir) candidates.push({ dir: legacyDir, requireCa: false });
  const rawDomains = options.rawDomains ?? settings.domains ?? 'localhost';
  const parsedDomains = String(rawDomains)
    .split(',')
    .map((d) => d.trim())
    .filter(Boolean);
  const requiredDomains = parsedDomains.length > 0 ? parsedDomains : ['localhost'];
  const reasons = [];
  for (const { dir, requireCa } of candidates) {
    const check = validateDevCertPair(dir, requiredDomains, { requireCa });
    if (check.ok) {
      return { key: check.key, cert: check.cert };
    }
    if (check.present || customDir) {
      reasons.push(check.reason);
    }
  }
  if (reasons.length > 0) {
    throw new Error(
      `No valid local TLS certificate pair found (${reasons.join('; ')}). ` +
      'Run "npm run certs:install" to generate or renew local development certificates.',
    );
  }
  return undefined;
}

function canRun(cmd, args, env) {
  if (!cmd) return false;
  if (path.isAbsolute(cmd) || cmd.includes('/') || cmd.includes('\\')) {
    if (!fs.existsSync(cmd)) return false;
  }
  const probe = spawnSync(cmd, args, { stdio: 'ignore', env });
  return !probe.error && probe.status === 0;
}

// The Windows launchers' own search for Git Bash. A bare "bash" can be the Linux
// one of WSL, which cannot open Windows paths. /u prints the path as UTF-16.
function findGitBash(env) {
  const found = spawnSync('cmd.exe', ['/d', '/u', '/s', '/c', `""${gitBashLauncher}" --path"`],
    { encoding: 'utf16le', env, windowsHide: true, windowsVerbatimArguments: true });
  return found.status === 0 ? found.stdout.trim() : '';
}

function companionToolDirs(bashBin) {
  if (!path.isAbsolute(bashBin) && !bashBin.includes('/') && !bashBin.includes('\\')) {
    return [];
  }
  const binDir = path.dirname(bashBin);
  const parentDir = path.dirname(binDir);
  const gitRoot = path.basename(parentDir).toLowerCase() === 'usr' ? path.dirname(parentDir) : parentDir;
  return [
    binDir,
    path.join(gitRoot, 'usr', 'bin'),
    path.join(gitRoot, 'mingw64', 'bin'),
  ].filter((d, i, arr) => arr.indexOf(d) === i && fs.existsSync(d));
}

function prependPath(env, dirs) {
  if (!dirs.length) return;
  const pathKey = Object.keys(env).find((k) => k.toUpperCase() === 'PATH') || 'PATH';
  const current = env[pathKey] || '';
  env[pathKey] = [...dirs, current].filter(Boolean).join(path.delimiter);
}

function runCli() {
  const preflightOnly = process.argv.includes('--preflight');
  const settings = readCertificateSettings();
  if (process.argv.includes('--print-certs-dir')) {
    if (settings.bindConflict) {
      console.error('TESSALLITE_CERTS_HOST_DIR conflicts with the resolved CERTS_DIR. Remove the independent bind override.');
      process.exit(1);
    }
    process.stdout.write(`${resolveCertsDir(settings)}\n`);
    return;
  }
  const configuredBash = settings.bash;
  const configuredOpenssl = settings.openssl;

  const childEnv = {
    ...process.env,
    CERTS_DIR: resolveCertsDir(settings),
    ...(settings.python ? { PYTHON_CMD: settings.python } : {}),
  };

  function resolveBash(env) {
    if (configuredBash) {
      if (canRun(configuredBash, ['--version'], env)) return configuredBash;
      console.error(
        `Certificate installation failed: configured TESSALLITE_GIT_BASH_BIN (${configuredBash}) is not a working bash executable. ` +
        'Update TESSALLITE_GIT_BASH_BIN in tessallite/.env or install Git for Windows.'
      );
      process.exit(1);
    }
    const bash = process.platform === 'win32' ? findGitBash(env) : 'bash';
    if (canRun(bash, ['--version'], env)) return bash;
    console.error(
      'Certificate installation failed: Git Bash (bash) was not found. ' +
      'Install Git for Windows (https://git-scm.com/download/win) or set TESSALLITE_GIT_BASH_BIN in tessallite/.env.'
    );
    process.exit(1);
  }

  const bashBin = resolveBash(childEnv);
  prependPath(childEnv, companionToolDirs(bashBin));

  function resolveOpenssl(env) {
    if (configuredOpenssl) {
      if (canRun(configuredOpenssl, ['version'], env)) return configuredOpenssl;
      console.error(
        `Certificate installation failed: configured TESSALLITE_OPENSSL_BIN (${configuredOpenssl}) is not a working openssl executable. ` +
        'Update TESSALLITE_OPENSSL_BIN in tessallite/.env or install OpenSSL / Git for Windows.'
      );
      process.exit(1);
    }
    const candidates = ['openssl'];
    for (const dir of companionToolDirs(bashBin)) {
      candidates.push(path.join(dir, 'openssl.exe'), path.join(dir, 'openssl'));
    }
    for (const candidate of candidates) {
      if (canRun(candidate, ['version'], env)) return candidate;
    }
    console.error(
      'Certificate installation failed: OpenSSL (openssl) was not found on PATH or in Git for Windows. ' +
      'Install OpenSSL / Git for Windows or set TESSALLITE_OPENSSL_BIN in tessallite/.env.'
    );
    process.exit(1);
  }

  const opensslBin = resolveOpenssl(childEnv);
  if (path.isAbsolute(opensslBin) || opensslBin.includes('/') || opensslBin.includes('\\')) {
    prependPath(childEnv, [path.dirname(opensslBin)]);
  }
  childEnv.TESSALLITE_OPENSSL_BIN = opensslBin;

  if (preflightOnly) {
    console.log(`Certificate prerequisites verified (bash: ${bashBin}, openssl: ${opensslBin})`);
    process.exit(0);
  }

  // --with-gateway also creates the gateway pair (tessallite/infra/
  // gateway-selfsigned.*), which the deploy mounts into core whether or not TLS
  // is switched on; the default leaves it alone, as a developer's certs:install does.
  const ownerArgs = process.argv.includes('--with-gateway') ? [owner] : [owner, '--frontend-only'];
  const result = spawnSync(bashBin, ownerArgs, {
    stdio: 'inherit',
    env: childEnv,
  });
  if (result.error) {
    console.error(`Certificate installation failed: ${result.error.message}. Ensure Git Bash and OpenSSL are available.`);
  }
  process.exit(result.status ?? 1);
}

if (process.argv[1] && path.resolve(process.argv[1]) === path.resolve(scriptPath)) {
  try {
    runCli();
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
