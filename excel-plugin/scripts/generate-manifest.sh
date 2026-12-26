#!/usr/bin/env sh
# generate-manifest.sh — produce manifest.xml and public/functions.json from
# their templates, substituting the deploy base URL and product release version.
#
# Usage:
#   bash scripts/generate-manifest.sh https://cloud.tessallite.io
#   bash scripts/generate-manifest.sh https://localhost:3443
#   PLUGIN_BASE_URL=https://cloud.tessallite.io bash scripts/generate-manifest.sh
#
# Outputs:
#   tessallite/excel-plugin/manifest.xml         (from manifest.xml.template)
#   tessallite/excel-plugin/public/functions.json (from public/functions.json.template)
#
# F-025-22: functions.json's `helpUrl` fields used to hard-code
# https://localhost:3443, so every cloud user's "Help on this function" link was
# broken. They are now templated in the same step as the manifest.
#
# Bug-11568: placeholders are replaced with Node, which the script already
# needs for the version mapping, so it runs wherever the add-in builds and its
# tests run; it no longer needs gettext's envsubst.
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TEMPLATE="${PLUGIN_DIR}/manifest.xml.template"
OUTPUT="${PLUGIN_OUTPUT_DIR:-${PLUGIN_DIR}}/manifest.xml"
FN_TEMPLATE="${PLUGIN_DIR}/public/functions.json.template"
FN_OUTPUT="${PLUGIN_OUTPUT_DIR:-${PLUGIN_DIR}/public}/functions.json"

PLUGIN_BASE_URL="${1:-${PLUGIN_BASE_URL:-https://localhost:3443}}"
# Public addresses are machine names: an IP address in the manifest breaks when
# the address changes and does not match a certificate issued for the name.
PLUGIN_HOST="$(printf '%s' "$PLUGIN_BASE_URL" | sed -e 's#^[A-Za-z][A-Za-z0-9+.-]*://##' -e 's#/.*$##' -e 's#^.*@##')"
case "$PLUGIN_HOST" in
  \[*)
    echo "WARN: PLUGIN_BASE_URL uses an IP address (${PLUGIN_HOST}); use the machine name the certificate covers." >&2 ;;
  *)
    if printf '%s' "${PLUGIN_HOST%:*}" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$'; then
      echo "WARN: PLUGIN_BASE_URL uses an IP address (${PLUGIN_HOST%:*}); use the machine name the certificate covers." >&2
    fi ;;
esac
PLUGIN_VERSION="${VITE_TESSALLITE_VERSION:-${TESSALLITE_VERSION:-$(tr -d '[:space:]' < "${PLUGIN_DIR}/../../VERSION")}}"
PLUGIN_MANIFEST_VERSION="$(node --input-type=module -e '
  import { pathToFileURL } from "node:url";
  const { officeManifestVersion } = await import(pathToFileURL(process.argv[1]).href);
  process.stdout.write(officeManifestVersion(process.argv[2]));
' "${PLUGIN_DIR}/../shared-ui/src/utils/addinManifestVersion.mjs" "$PLUGIN_VERSION")"

# render TEMPLATE OUTPUT NAME... — replace each ${NAME} with that exported value.
render() {
  node --input-type=module -e '
    import { readFileSync, writeFileSync } from "node:fs";
    const [template, output, ...names] = process.argv.slice(1);
    let text = readFileSync(template, "utf8");
    for (const name of names) text = text.replaceAll("${" + name + "}", process.env[name]);
    writeFileSync(output, text);
  ' "$@"
}

if [ ! -f "$TEMPLATE" ]; then
  echo "ERROR: template not found: ${TEMPLATE}" >&2
  exit 1
fi

export PLUGIN_BASE_URL PLUGIN_MANIFEST_VERSION
render "$TEMPLATE" "$OUTPUT" PLUGIN_BASE_URL PLUGIN_MANIFEST_VERSION
echo "manifest.xml written for ${PLUGIN_BASE_URL}"

if [ -f "$FN_TEMPLATE" ]; then
  render "$FN_TEMPLATE" "$FN_OUTPUT" PLUGIN_BASE_URL
  echo "public/functions.json written for ${PLUGIN_BASE_URL}"
else
  echo "WARN: functions template not found: ${FN_TEMPLATE} (functions.json left unchanged)" >&2
fi
