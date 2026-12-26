#!/usr/bin/env bash
# =============================================================================
# Tessallite Community — verify a release bundle against the release key.
#
# Two checks, one trusted key:
#
#   ./verify-bundle.sh tessallite-community-<version>.tar.gz [KEY]
#       BEFORE extracting. Authenticates the archive with the DETACHED manifest
#       published next to it:
#         tessallite-community-<version>.tar.gz                 (the archive)
#         tessallite-community-<version>.tar.gz.SHA256SUMS      (SHA-256 of the archive)
#         tessallite-community-<version>.tar.gz.SHA256SUMS.sig  (Ed25519 signature)
#       Use an independent copy of this script from the official Tessallite
#       source checkout. Its copy inside the archive cannot establish trust.
#   bash verify-bundle.sh --install ARCHIVE --license FILE [INSTALLER OPTIONS]
#       Authenticate, extract into the current directory, and start installation.
#   bash verify-bundle.sh --prepare ARCHIVE
#       Authenticate and extract for configuration before installation.
#
#   ./verify-bundle.sh --extracted DIR
#       AFTER extracting. Authenticates DIR/SHA256SUMS with DIR/SHA256SUMS.sig and
#       checks every file it lists, the image archive included, and that no image
#       archive is unlisted. install.sh runs this before it loads any image.
#
# The trusted keys are the tessallite.io release keys below. During a key rotation
# the list holds the current and the next key. KEY, or
# TESSALLITE_RELEASE_TRUSTED_KEY in the environment, replaces the list as
# "<key id>:<base64 public key>[,<key id>:<base64 public key>...]" (a bare base64
# key takes the first default id). The key id on line 1 of the signature file
# selects the key, and must name a trusted one.
#
# Signature checks use the python3 `cryptography` package when installed, and
# otherwise OpenSSL 3 (`openssl pkeyutl -rawin`).
#
# Exit codes: 0 = authentic + intact; non-zero = DO NOT EXTRACT / DO NOT INSTALL
# (corrupt, tampered, untrusted, or missing companions).
# =============================================================================
set -euo pipefail

# Release verifier keys (public, not secret) — keys the product also has built in
# to verify licences.
DEFAULT_TRUSTED_KEYS="tessallite-prod-2026:/by3PGaeLD425bBkMrAbD2NeHROHyjLHVA37pS5w3+0="

RED=$'\e[31m'; GRN=$'\e[32m'; RST=$'\e[0m'
die()  { echo "${RED}VERIFY FAILED${RST} $*" >&2; exit 1; }
ok()   { echo "${GRN}OK${RST}  $*"; }

# trusted_keys SPEC -> sets TRUSTED_KEYS
trusted_keys() {
  case "$1" in
    "") TRUSTED_KEYS="$DEFAULT_TRUSTED_KEYS" ;;
    *:*) TRUSTED_KEYS="$1" ;;
    *) TRUSTED_KEYS="${DEFAULT_TRUSTED_KEYS%%:*}:$1" ;;
  esac
}

# select_key ID -> sets KEY_ID and PUBKEY_B64 from TRUSTED_KEYS
select_key() {
  local entry entries
  KEY_ID="$1"; PUBKEY_B64=""
  IFS=, read -ra entries <<< "$TRUSTED_KEYS"
  for entry in "${entries[@]}"; do
    if [ -n "$KEY_ID" ] && [ "${entry%%:*}" = "$KEY_ID" ]; then PUBKEY_B64="${entry#*:}"; fi
  done
  [ -n "$PUBKEY_B64" ]
}

PY_BIN=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1; then PY_BIN="$c"; break; fi
done
[ -n "$PY_BIN" ] || die "python3 is required to verify the bundle."

# verify_signature SUMS SIG — authenticate SUMS before anything trusts it.
verify_signature() {
  local sums="$1" sig="$2" sig_key_id
  sig_key_id=$(head -1 "$sig" | tr -d '\r')
  select_key "$sig_key_id" \
    || die "$(basename "$sig") is signed by key id '${sig_key_id}', which is not a trusted release key."
  "$PY_BIN" - "$PUBKEY_B64" "$sums" "$sig" <<'PY' \
    || die "signature check FAILED — $(basename "$sums") was NOT signed by the trusted release key."
import base64, os, subprocess, sys, tempfile

pub_b64, sums_path, sig_path = sys.argv[1:4]
lines = open(sig_path, encoding="utf-8").read().splitlines()
if len(lines) < 2:
    sys.exit("the signature file must hold the key id and the signature")
sig = base64.b64decode(lines[1])
pub = base64.b64decode(pub_b64)
data = open(sums_path, "rb").read()
try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except ImportError:
    # OpenSSL 3: wrap the raw key in its SubjectPublicKeyInfo DER form.
    with tempfile.TemporaryDirectory() as tmp:
        key, sig_file = os.path.join(tmp, "key.der"), os.path.join(tmp, "sig.bin")
        open(key, "wb").write(bytes.fromhex("302a300506032b6570032100") + pub)
        open(sig_file, "wb").write(sig)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key, "-keyform", "DER",
             "-rawin", "-in", sums_path, "-sigfile", sig_file],
            capture_output=True,
        )
        if result.returncode != 0:
            sys.exit("install the python3 'cryptography' package or OpenSSL 3 to check the signature, "
                     "or the signature is invalid: " + result.stderr.decode(errors="replace").strip())
else:
    Ed25519PublicKey.from_public_bytes(pub).verify(sig, data)
PY
}

verify_archive() {
  local tar="$1" sums sig manifest_line manifest_hex manifest_name actual_hex
  [ -f "$tar" ] || die "archive not found: $tar"
  sums="${tar}.SHA256SUMS"
  sig="${tar}.SHA256SUMS.sig"
  [ -f "$sums" ] || die "detached manifest not found: $sums (download it next to the archive from tessallite.io)."
  [ -f "$sig" ]  || die "detached signature not found: $sig (download it next to the archive from tessallite.io)."

  # 1. Authenticity FIRST: a forged manifest is rejected before it is parsed.
  verify_signature "$sums" "$sig"
  ok "signature is valid (signed by the release key ${KEY_ID})"

  # 2. Integrity of the ARCHIVE YOU HAVE. Not `sha256sum -c`, which checks
  # whatever file the manifest names: the manifest must name this archive, and
  # its digest is computed here.
  manifest_line=$(head -1 "$sums")
  manifest_hex=$(echo "$manifest_line" | awk '{print $1}')
  manifest_name=$(echo "$manifest_line" | awk '{print $2}')
  [ -n "$manifest_hex" ] && [ -n "$manifest_name" ] || die "manifest is empty or malformed."
  [ "$manifest_name" = "$(basename "$tar")" ] \
    || die "manifest names '${manifest_name}' but you asked to verify '$(basename "$tar")'; the manifest may belong to a different archive."
  if command -v sha256sum >/dev/null 2>&1; then
    actual_hex=$(sha256sum "$tar" | awk '{print $1}')
  elif command -v shasum >/dev/null 2>&1; then
    actual_hex=$(shasum -a 256 "$tar" | awk '{print $1}')
  else
    die "need sha256sum or shasum on PATH to verify the archive digest."
  fi
  [ "$actual_hex" = "$manifest_hex" ] \
    || die "archive digest does NOT match the signed manifest — the download is corrupt or has been tampered with. Do not extract."
  ok "archive digest matches the signed manifest ($(basename "$tar"))"
  echo
  echo "${GRN}Bundle verified.${RST} Safe to extract:"
  echo "  bash verify-bundle.sh --prepare $(basename "$tar")"
}

verify_extracted() {
  local dir="$1"
  [ -f "$dir/SHA256SUMS" ] && [ -f "$dir/SHA256SUMS.sig" ] \
    || die "$dir has no SHA256SUMS and SHA256SUMS.sig: it is not an extracted release bundle."
  verify_signature "$dir/SHA256SUMS" "$dir/SHA256SUMS.sig"
  "$PY_BIN" - "$dir" <<'PY' || die "the extracted bundle does not match its signed SHA256SUMS. Do not install; extract a verified archive again."
import hashlib, pathlib, sys

root = pathlib.Path(sys.argv[1])
listed, failures = set(), []
for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    digest, _, name = line.partition("  ")
    # Names are checked, not resolved: a staged copy may link to the extracted files.
    if not name or name.startswith("/") or "\\" in name or ".." in pathlib.PurePosixPath(name).parts:
        failures.append(f"unsafe path in SHA256SUMS: {name!r}")
        continue
    listed.add(name)
    path = root / name
    if not path.is_file():
        failures.append(f"missing: {name}")
        continue
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    if h.hexdigest() != digest:
        failures.append(f"changed: {name}")
for image in sorted((root / "images").glob("*.tar")):
    if f"images/{image.name}" not in listed:
        failures.append(f"not signed: images/{image.name}")
if failures:
    sys.stderr.write("\n".join(failures) + "\n")
    sys.exit(1)
PY
  ok "extracted bundle matches its signed SHA256SUMS (release key ${KEY_ID})"
}

# Work on one private copy so the bytes verified are the bytes extracted,
# even if the download directory is writable by another process.
prepare_archive() (
  local mode="$1" archive="$2" name root work license=""
  shift 2
  name=$(basename "$archive")
  case "$name" in tessallite-community-*.tar.gz) ;; *) die "expected a Tessallite release archive (.tar.gz)." ;; esac
  root=${name%.tar.gz}
  if [ "$mode" = "--install" ]; then
    [ "${1:-}" = "--license" ] && [ -f "${2:-}" ] \
      || die "--install requires --license FILE before installer options."
    license="$2"
    shift 2
  else
    [ "$#" -eq 0 ] || die "--prepare takes only the archive path."
  fi
  [ ! -e "$root" ] && [ ! -L "$root" ] || die "$root already exists. Use its verified installer to re-run, or prepare in a new directory."
  work=$(mktemp -d "./.tessallite-verify.XXXXXXXX")
  local incomplete=""
  trap 'rm -rf -- "$work"; if [ -n "$incomplete" ]; then rm -rf -- "$incomplete"; fi' EXIT
  for suffix in "" .SHA256SUMS .SHA256SUMS.sig; do
    cp -- "${archive}${suffix}" "$work/${name}${suffix}"
  done
  verify_archive "$work/$name"
  # Reserve the directory before extraction so concurrent launches cannot
  # overwrite it. Remove incomplete preparation if extraction or copying fails.
  mkdir -m 700 -- "$root"
  incomplete="$root"
  tar --no-same-owner --strip-components=1 -xzf "$work/$name" -C "$root"
  [ -f "$root/install.sh" ] && [ ! -L "$root/install.sh" ] \
    || die "the verified archive does not contain the expected installer."
  if [ -n "$license" ]; then
    cp -- "$license" "$root/license.json"
  fi
  incomplete=""
  rm -rf -- "$work"
  if [ "$mode" = "--install" ]; then
    bash "./$root/install.sh" "$@"
  else
    ok "prepared verified directory $root"
  fi
)

case "${1:-}" in
  --install|--prepare)
    [ -n "${2:-}" ] || die "$1 requires a release archive."
    trusted_keys "${TESSALLITE_RELEASE_TRUSTED_KEY:-}"
    prepare_archive "$@" ;;
  --extracted)
    [ -n "${2:-}" ] || die "usage: $0 --extracted DIR"
    trusted_keys "${TESSALLITE_RELEASE_TRUSTED_KEY:-}"
    verify_extracted "$2" ;;
  ""|-h|--help)
    die "usage: $0 --install ARCHIVE --license FILE [OPTIONS] | --prepare ARCHIVE | ARCHIVE [KEY] | --extracted DIR" ;;
  *)
    trusted_keys "${2:-${TESSALLITE_RELEASE_TRUSTED_KEY:-}}"
    verify_archive "$1" ;;
esac
