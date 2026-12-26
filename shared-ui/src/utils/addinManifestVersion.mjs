// Bug-11477: Office installs an updated manifest only when its four-part
// version increases, so the fourth part orders builds of one release core:
// internal builds (-dev.<sha> and other suffixes) 0, candidate -rc.N N, stable
// STABLE_PART. Successive candidates and the promotion to stable therefore
// always raise the version, and the next core sorts above every build of this one.
const STABLE_PART = 9999;

/** Office's manifest uses the numeric product-version core plus an ordering fourth part. */
export function officeManifestVersion(version) {
  const parsed = /^(\d+\.\d+\.\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(version.trim());
  if (!parsed) throw new Error('A product release version is required for the Excel manifest.');
  const [, core, pre] = parsed;
  if (pre === undefined) return `${core}.${STABLE_PART}`;
  const candidate = /^rc\.(\d+)$/.exec(pre);
  if (!candidate) return `${core}.0`;
  const n = Number(candidate[1]);
  if (n < 1 || n >= STABLE_PART) {
    throw new Error(`Release candidate number must be between 1 and ${STABLE_PART - 1} for the Excel manifest.`);
  }
  return `${core}.${n}`;
}
