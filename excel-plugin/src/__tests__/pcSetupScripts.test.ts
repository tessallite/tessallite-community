// PC setup scripts on the add-in share (pc-setup/): a failed certificate step
// must never be reported as success.
import { readFileSync, readdirSync } from 'fs';
import { join, resolve } from 'path';

const dir = resolve(__dirname, '../../pc-setup');
const read = (f: string) => readFileSync(join(dir, f), 'utf8');

describe('pc-setup scripts', () => {
  it('compare exit codes exactly: "if errorlevel 1" reads the negative certutil codes as success', () => {
    for (const f of readdirSync(dir).filter((n) => /\.(cmd|bat)$/i.test(n))) {
      expect(read(f)).not.toMatch(/^\s*if\s+(not\s+)?errorlevel\b/im);
    }
  });

  it('identify the certificate authority by thumbprint, never by its name', () => {
    const ps = read('setup-this-pc.ps1');
    expect(ps).not.toMatch(/-delstore/i);
    expect(ps).not.toMatch(/certutil[^\n]*-store\b/i);
    expect(ps).toMatch(/Cert:\\LocalMachine\\Root\\\$thumb/);
  });

  // Bug-12149: Windows revocation checking refuses a server whose revocation
  // status it cannot obtain, while .NET requests (the old check) skip it.
  it('install the revocation list by its hash and check HTTPS with revocation on', () => {
    const ps = read('setup-this-pc.ps1');
    expect(ps).toMatch(/SystemCertificates\\CA\\CRLs\\\$crlHash/);
    expect(ps).toMatch(/Store = 'CA'; Path = \$tempCrl/);
    expect(ps).toMatch(/System32\\curl\.exe/);
    expect(ps).not.toMatch(/ssl-no-revoke|ssl-revoke-best-effort|Invoke-WebRequest/i);
  });

  // Bug-12317: cmd.exe expands %VARIABLES% and metacharacters even inside
  // quotes, so an elevated command shell must never receive a temporary path.
  it('elevate the native certutil.exe directly, never a command shell', () => {
    const ps = read('setup-this-pc.ps1');
    expect(ps).not.toMatch(/cmd(\.exe)?['"]?\s*-ArgumentList|['"]\/c['"]/i);
    expect(ps).toMatch(/Join-Path \(\[Environment\]::SystemDirectory\) 'certutil\.exe'/);
    expect(ps).toMatch(/-ArgumentList @\('-addstore', \$store, \('"\{0\}"' -f \$file\)\) -Verb RunAs/);
  });

  // Bug-19618: with two shared folders marked for the menu, Excel deletes the
  // user's whole list of trusted folders at its next start.
  it('looks for another marked shared folder before it marks its own, and never changes it', () => {
    const step = read('setup-this-pc.ps1').split('# --- 5.')[1];
    const guard = step.indexOf('if ($marked)');
    expect(step).toMatch(/PSChildName -ne \$catalogId/);
    expect(step).toMatch(/StartsWith\('\\\\'\) -and \$_\.Flags -eq 1/);
    expect(guard).toBeGreaterThan(-1);
    expect(guard).toBeLessThan(step.indexOf('-Name Flags -Value 1'));
    // Every write goes to the script's own entry.
    for (const write of step.match(/^.*\b(?:New-Item|New-ItemProperty|Set-ItemProperty|Remove-Item\w*)\b.*$/gm) ?? []) {
      expect(write).toMatch(/(?:New|Set)-Item(?:Property)? -(?:Literal)?Path \$key /);
    }
  });
});
